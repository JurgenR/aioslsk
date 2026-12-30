"""Taking over the shares and transfers of version 1

The files in ``v1.6.4`` and ``v1.7.4`` were written by those versions, with
made-up names. The ones that need files on disk are made by the tests
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import dbm
from dataclasses import replace
import errno
import importlib
import json
import os
from pathlib import Path
import pickle
import pickletools
import shutil
import sqlite3
import sys
from typing import Any, TypeVar

import pytest

from aioslsk._core.shares.metadata import EXTRACTOR_VERSION, decode_attributes, encode_attributes, mutagen_extractor
from aioslsk._core.shares.layout import local_path, plan_layout
from aioslsk._core.shares import walk as walk_module
from aioslsk._core.shares.walk import mount_of
from aioslsk._model.enums import TransferDirection, TransferFailure, TransferState
from aioslsk._store.db import Database
from aioslsk._store.shares_index import SharesIndex, StoredFile, StoredShare
from aioslsk._store.transfer_store import StoredTransfer, TransferStore
from aioslsk._util.config_view import ConfigView
from aioslsk._util.fileops import FileOps
from aioslsk.config import (
    Config,
    Credentials,
    DownloadConfig,
    ExcludeRules,
    SharedDirectoryConfig,
    SharesConfig,
    TransferConfig,
)
from aioslsk.errors import DataDirLockedError, StoreError
from aioslsk.migrate import ImportReport, import_v1_data
from aioslsk.migrate.__main__ import main
from aioslsk.migrate import _caches, _data
from aioslsk.migrate._caches import V1Direction, V1File, V1State, read_shares, read_transfers
from tests.unit.migrate import v1_caches
from tests.unit.migrate.v1_caches import (
    DirectoryShareMode,
    SharedDirectory,
    Transfer,
    dump,
    write_raw,
    write_shares,
    write_transfers,
)

T = TypeVar('T')

FILES = Path(__file__).parent / 'files'
AUDIO = Path(__file__).parents[1] / 'resources' / 'shared'
WRITTEN = ('v1.6.4', 'v1.7.4', 'v1.7.4-sqlite')
REMOTE = '@@aaaaa\\Music\\song.mp3'


def name(module: str, qualified_name: str) -> bytes:
    """The opcodes of a pickle that refer to something"""
    return text(module) + text(qualified_name) + b'\x93'


def text(value: str) -> bytes:
    return b'\x8c' + bytes([len(value)]) + value.encode()


STATE = name('aioslsk.transfer.state', 'TransferState.State')
GETATTR = name('builtins', 'getattr')


class Crash(BaseException):
    """The process is gone at this point"""


class Evil:
    """Runs a command when it is read"""

    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def __reduce__(self) -> tuple[object, ...]:
        return Path.touch, (self.marker,)


class World:
    """A version 1 that was used, and the configuration of this version"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.music = root / 'music'
        self.downloads = root / 'downloads'
        self.music.mkdir()
        self.downloads.mkdir()
        self.config = Config(
            Credentials('someone', 'secret'),
            data_dir=root / 'data',
            transfers=TransferConfig(download=DownloadConfig(directory=self.downloads)),
            shares=SharesConfig((SharedDirectoryConfig(self.music),)),
        )

    def file(self, path: str, content: bytes = b'x') -> Path:
        file = self.music / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        return file

    def shares(self, *shares: SharedDirectory, **kwargs: Any) -> ImportReport:
        path = self.root / 'shares_index'
        path.unlink(missing_ok=True)
        return import_v1_data(self.config, shares_cache=write_shares(path, *shares), **kwargs)

    def transfers(self, *transfers: Transfer, **kwargs: Any) -> ImportReport:
        path = self.root / 'transfers'
        path.unlink(missing_ok=True)
        return import_v1_data(self.config, transfers_cache=write_transfers(path, *transfers), **kwargs)

    def one(self, *args: Any, **kwargs: Any) -> tuple[StoredTransfer, ImportReport]:
        report = self.transfers(Transfer('alice', REMOTE, *args, **kwargs))
        [row] = self.rows()
        return row, report

    def ask(self, fn: Callable[[Database], Coroutine[Any, Any, T]]) -> T:
        async def run() -> T:
            database = Database(ConfigView.fixed(self.root / 'data'))
            await database.open()
            try:
                return await fn(database)

            finally:
                await database.close()

        return asyncio.run(run())

    def rows(self) -> list[StoredTransfer]:
        return self.ask(lambda database: TransferStore(database).load())

    def index(self) -> tuple[tuple[StoredShare, ...], dict[str, StoredFile]]:
        async def read(database: Database) -> tuple[tuple[StoredShare, ...], dict[str, StoredFile]]:
            index = SharesIndex(database)
            assert await index.open()
            assert await index.extractor_version() == EXTRACTOR_VERSION
            shares = await index.shares()
            files = [file for share in shares for file in await index.files(share.id, after=0, limit=10_000)]
            return shares, {file.path: file for file in files}

        return self.ask(read)

    def dump(self) -> list[object]:
        """Everything that is stored"""

        def read(connection: Any) -> list[object]:
            tables = ('transfers', 'shares', 'folders', 'files', 'meta')
            return [connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in tables]

        return self.ask(lambda database: database.write(read))


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


class TestFilesOfVersion1:
    @pytest.mark.parametrize('version', WRITTEN)
    def test_the_shares_are_read(self, version: str):
        shares, skipped = read_shares(FILES / version / 'shares_index')

        assert skipped == []
        assert [(share.path, share.alias, share.broken) for share in shares] == [
            (Path('/home/someone/Music'), 'abcde', 0),
            (Path('/home/someone/Private'), 'fghij', 0),
            (Path('/home/someone/Books'), 'klmno', 0),
        ]
        assert set(map(repr, shares[0].files)) == {
            repr(V1File('', 'loose.mp3', 1700000000.25, {0: 320, 1: 180, 2: 0})),
            repr(V1File('Band/Album', 'song.flac', 1700000001.5, {1: 200, 4: 44100, 5: 16})),
            repr(V1File('Band/Album', 'cover.jpg', 1700000002.0, {})),
            repr(V1File('Bänd', 'new.ogg', 1700000003.0, None)),
        }

    @pytest.mark.parametrize('version', WRITTEN)
    def test_the_transfers_are_read(self, version: str):
        transfers, skipped = read_transfers(FILES / version / 'transfers')

        assert skipped == []
        assert len(transfers) == 10
        [half] = [transfer for transfer in transfers if transfer.remote_path.endswith('half.mp3')]
        assert (half.direction, half.username, half.state) == (V1Direction.DOWNLOAD, 'alice', V1State.INCOMPLETE)
        assert half.local_path == Path('/home/someone/Downloads/half.mp3')
        assert (half.size, half.transferred) == (1000, 400)
        assert (half.started_at, half.finished_at) == (1700000000.0, 1700000010.0)
        [refused] = [transfer for transfer in transfers if transfer.state is V1State.FAILED]
        assert refused.fail_reason == 'File not shared.'

    @pytest.mark.parametrize('version', WRITTEN)
    def test_nothing_is_written_next_to_them(self, version: str, tmp_path: Path):
        directory = shutil.copytree(FILES / version, tmp_path / 'v1')
        before = {path.name: path.read_bytes() for path in directory.iterdir()}

        read_shares(directory / 'shares_index')
        read_transfers(directory / 'transfers')

        assert {path.name: path.read_bytes() for path in directory.iterdir()} == before

    @pytest.mark.parametrize('version', WRITTEN)
    def test_a_copy_that_cannot_be_written_to(self, version: str, tmp_path: Path):
        directory = shutil.copytree(FILES / version, tmp_path / 'v1')
        directory.chmod(0o555)
        try:
            assert len(read_transfers(directory / 'transfers')[0]) == 10

        finally:
            directory.chmod(0o755)

    @pytest.mark.parametrize('version', WRITTEN)
    def test_the_transfers_are_taken_over(self, version: str, world: World):
        report = import_v1_data(world.config, transfers_cache=FILES / version / 'transfers')

        rows = {(row.username, row.remote_path.rpartition('\\')[2]): row.state for row in world.rows()}
        assert rows['alice', 'queued.mp3'] is TransferState.QUEUED
        assert rows['alice', 'half.mp3'] is TransferState.QUEUED
        assert rows['bob', 'done.mp3'] is TransferState.COMPLETE
        assert rows['bob', 'refused.mp3'] is TransferState.FAILED
        assert rows['bob', 'stopped.mp3'] is TransferState.ABORTED
        assert rows['bob', 'paused.mp3'] is TransferState.PAUSED
        assert rows['carol', 'loose.mp3'] is TransferState.COMPLETE
        assert rows['dave', 'loose.mp3'] is TransferState.ABORTED
        # The path of the other one is only absolute where version 1 ran
        assert report.transfers == (9 if sys.platform == 'win32' else 10)

    def test_the_tests_write_the_same_names(self, world: World):
        """What the other tests read refers to the same as the real files"""

        def names(data: bytes) -> set[str]:
            texts: list[str] = []
            result: set[str] = set()
            for opcode, argument, _ in pickletools.genops(data):
                if opcode.name == 'STACK_GLOBAL':
                    result.add(texts[-1])

                elif isinstance(argument, str):
                    texts.append(argument)

            return result

        with dbm.open(str(FILES / 'v1.7.4' / 'transfers'), 'r') as database:
            real = names(database[database.keys()[0]])

        assert names(dump(Transfer('alice', REMOTE, 'QUEUED'))) == real
        with dbm.open(str(FILES / 'v1.7.4' / 'shares_index'), 'r') as database:
            real = names(database[b'index'])

        world.file('a')
        assert names(dump([SharedDirectory(world.music, 'abcde', {'a': []})])) == real


class TestDatabases:
    @pytest.mark.parametrize('module', ['dbm.gnu', 'dbm.ndbm', 'dbm.dumb', 'dbm.sqlite3'])
    def test_every_kind_is_read(self, module: str, tmp_path: Path):
        try:
            kind = importlib.import_module(module)

        except ImportError:
            pytest.skip(f"this Python does not have {module}")

        with kind.open(str(tmp_path / 'transfers'), 'c') as database:
            for name in ('one', 'two'):
                database[name.encode()] = dump(Transfer('alice', name, 'QUEUED'))

        transfers, _ = read_transfers(tmp_path / 'transfers')

        assert {transfer.remote_path for transfer in transfers} == {'one', 'two'}

    @pytest.mark.parametrize('name', ['transfers.dat', 'transfers.dir'])
    def test_the_name_of_a_file_that_was_made(self, name: str):
        assert len(read_transfers(FILES / 'v1.7.4' / name)[0]) == 10

    def test_changes_that_are_still_in_the_log(self, tmp_path: Path):
        """Version 1 was killed: the last changes are not in the file itself"""
        path = write_transfers(tmp_path / 'transfers', Transfer('alice', 'one', 'QUEUED'))
        writer = sqlite3.connect(path)
        try:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("INSERT INTO Dict VALUES (?, ?)", (b'x', dump(Transfer('alice', 'two', 'QUEUED'))))
            writer.commit()

            transfers, _ = read_transfers(path)

        finally:
            writer.close()

        assert {transfer.remote_path for transfer in transfers} == {'one', 'two'}

    def test_nothing_there(self, world: World):
        with pytest.raises(FileNotFoundError):
            import_v1_data(world.config, transfers_cache=world.root / 'transfers')

        assert not (world.root / 'data').exists()

    @pytest.mark.parametrize('content', [b'', b'something else', b'SQLite format 3\x00 and no more'])
    def test_another_file(self, content: bytes, world: World):
        (world.root / 'transfers').write_bytes(content)

        with pytest.raises(ValueError, match=r'is not a file of version 1'):
            import_v1_data(world.config, transfers_cache=world.root / 'transfers')

        assert not (world.root / 'data').exists()

    def test_a_kind_that_this_python_does_not_have(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.setattr(dbm, 'whichdb', lambda path: 'dbm.gnu')
        # What it looks like after none of the others was found
        monkeypatch.setattr(dbm, '_modules', {})
        monkeypatch.setattr(dbm, '_defaultmod', dbm)

        with pytest.raises(ValueError, match=r'the one that version 1 was used with'):
            read_transfers(tmp_path / 'transfers')

    def test_the_transfers_are_not_the_shares(self, tmp_path: Path):
        path = write_transfers(tmp_path / 'transfers', Transfer('alice', REMOTE, 'QUEUED'))

        with pytest.raises(ValueError, match=r'has no shares'):
            read_shares(path)


class TestPicklesOfOthers:
    def test_a_function_is_not_called(self, world: World):
        marker = world.root / 'marker'
        evil = pickle.dumps(Evil(marker), protocol=4)
        shares = write_raw(world.root / 'shares_index', {b'index': evil})
        transfers = write_raw(world.root / 'transfers', {b'x': evil})

        with pytest.raises(ValueError, match=r'refers to'):
            import_v1_data(world.config, shares_cache=shares)

        with pytest.raises(ValueError, match=r'refers to'):
            import_v1_data(world.config, transfers_cache=transfers)

        assert not marker.exists()
        assert not (world.root / 'data').exists()
        pickle.loads(evil)
        assert marker.exists()

    @pytest.mark.parametrize(
        'data',
        [
            b"cos\nsystem\n(S'true'\ntR.",
            b"c__builtin__\neval\n(S'1'\ntR.",
            b"(S'true'\nios\nsystem\n.",
            # Something of a class that is allowed
            b'\x80\x04' + name('aioslsk.transfer.model', 'Transfer.__init__') + b'.',
            b'\x80\x04' + name('aioslsk.transfer.state', 'TransferState') + b'.',
            # getattr, of something else than an enum
            b'\x80\x04' + GETATTR + text('a') + text('upper') + b'\x86R.',
            b'\x80\x04' + GETATTR + name('aioslsk.transfer.model', 'Transfer') + text('__init__') + b'\x86R.',
        ],
    )
    def test_only_the_names_of_version_1(self, data: bytes, tmp_path: Path):
        path = write_raw(tmp_path / 'transfers', {b'x': data})

        with pytest.raises(ValueError, match=r'which version 1 does not store'):
            read_transfers(path)

    def test_an_enum_that_is_stored_by_name(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        """As Python 3.11 did at first"""
        for cls in (v1_caches.TransferDirection, v1_caches.TransferState.State):
            monkeypatch.setattr(cls, '__reduce_ex__', lambda self, protocol: (getattr, (type(self), self.name)))

        path = write_transfers(tmp_path / 'transfers', Transfer('alice', REMOTE, 'PAUSED'))
        assert b'getattr' in dump(Transfer('alice', REMOTE, 'PAUSED'))

        [transfer], _ = read_transfers(path)
        assert (transfer.direction, transfer.state) == (V1Direction.DOWNLOAD, V1State.PAUSED)

    def test_what_is_allowed_cannot_be_changed(self, tmp_path: Path):
        """A pickle can also set values of what it refers to"""
        values = b'}' + text('_value_') + b'K\x07s'
        member = b'\x80\x04' + STATE + b'K\x01\x85R' + values + b'b.'
        a_class = b'\x80\x04' + STATE + b'N' + values + b'\x86b.'
        getter = b'\x80\x04' + GETATTR + values + b'b.'
        path = write_raw(tmp_path / 'transfers', {b'1': member, b'2': a_class, b'3': getter})

        transfers, skipped = read_transfers(path)

        assert transfers == []
        assert ['it changes something' in reason for reason in skipped] == [True, False, True]
        assert '__setstate__' in skipped[1]
        assert V1State.QUEUED.value == 1

    def test_damaged_transfers_are_left_out(self, tmp_path: Path):
        whole = dump(Transfer('alice', REMOTE, 'QUEUED'))
        values: dict[bytes, bytes] = {str(cut).encode(): whole[:cut] for cut in range(len(whole))}
        values |= {b'number': pickle.dumps(3), b'whole': whole}

        transfers, skipped = read_transfers(write_raw(tmp_path / 'transfers', values))

        assert len(transfers) == 1
        assert len(skipped) == len(values) - 1

    def test_damaged_shares(self, tmp_path: Path):
        whole = dump([SharedDirectory(tmp_path, 'abcde', {})])

        with pytest.raises(ValueError, match=r'damaged'):
            read_shares(write_raw(tmp_path / 'cut', {b'index': whole[:-20]}))

        with pytest.raises(ValueError, match=r'has no shares'):
            read_shares(write_raw(tmp_path / 'number', {b'index': pickle.dumps(3)}))

    @pytest.mark.parametrize(
        ('name', 'value'),
        [('username', None), ('username', ''), ('remote_path', 5), ('direction', 1), ('state', 'QUEUED')],
    )
    def test_a_transfer_with_other_values(self, name: str, value: object, tmp_path: Path):
        transfer = Transfer('alice', REMOTE, 'QUEUED')
        setattr(transfer, name, value)

        transfers, skipped = read_transfers(write_raw(tmp_path / 'transfers', {b'x': dump(transfer)}))

        assert transfers == []
        assert skipped == ["a transfer : it is not stored in the way of version 1"]

    @pytest.mark.parametrize('moment', [-1.0, float('nan'), float('inf'), 1e300, 10**400, 'now', None])
    def test_a_time_that_is_none(self, moment: object, tmp_path: Path):
        """A date that does not exist would keep the client from starting"""
        path = write_transfers(tmp_path / 'transfers', Transfer('alice', REMOTE, 'COMPLETE', start_time=moment))

        assert read_transfers(path)[0][0].started_at is None

    def test_shares_with_other_values(self, world: World):
        world.file('a')
        good, no_path, bad_item = (SharedDirectory(world.music, name, {'a': []}) for name in ('one', 'two', 'three'))
        no_path.absolute_path = None  # type: ignore[assignment]
        next(iter(bad_item.items)).filename = None  # type: ignore[assignment]

        shares, skipped = read_shares(write_shares(world.root / 'shares_index', good, no_path, bad_item, 'text'))

        assert [(share.alias, len(share.files), share.broken) for share in shares] == [('one', 1, 0), ('three', 0, 1)]
        assert len(skipped) == 2

    @pytest.mark.parametrize('attributes', [5, [5], [(1, 2, 3)], [('a', 1)], [(1, None)]])
    def test_attributes_with_other_values(self, attributes: object, world: World):
        world.file('a')
        path = write_shares(world.root / 'shares_index', SharedDirectory(world.music, 'abcde', {'a': attributes}))

        assert read_shares(path)[0][0].files[0].attributes is None


class TestShares:
    def test_the_files_and_their_attributes(self, world: World):
        flac = world.file('Band/Album/song.flac', b'123')
        report = world.shares(
            SharedDirectory(world.music, 'abcde', {'Band/Album/song.flac': [(1, 200), (4, 44100), (5, 16)]})
        )

        shares, files = world.index()
        assert report == ImportReport(shares=1, files=1, attributes=1, transfers=0, resumed=0, skipped=())
        assert [(share.path, share.default_name, share.scanned_at) for share in shares] == [
            (str(world.music), '@@abcde', None)
        ]
        assert world.ask(lambda database: SharesIndex(database).mount(shares[0].id)) == mount_of(world.music)
        file = files['Band\\Album\\song.flac']
        assert (file.size, file.modified) == (3, flac.stat().st_mtime_ns)
        attributes = decode_attributes(file.attributes)
        assert (attributes.duration, attributes.sample_rate, attributes.bit_depth) == (200, 44100, 16)

    def test_the_attributes_are_the_ones_that_a_scan_reads(self, world: World):
        """The numbers are what version 1.7.4 read from these files"""
        read = {
            'Kevin_MacLeod-Galway.flac': [(1, 15), (4, 44100), (5, 16)],
            'Kevin_MacLeod-Galway.mp3': [(0, 128), (1, 15), (2, 0)],
            'Hot_Test_Album/CD01/01-Hot_Artist-Hot_Test_Song.mp3': [(0, 205), (1, 3), (2, 1)],
        }
        for name in read:
            world.file(name, (AUDIO / name).read_bytes())

        assert world.shares(SharedDirectory(world.music, 'abcde', read)).attributes == 3

        _, files = world.index()
        for name in read:
            assert files[name.replace('/', '\\')].attributes == encode_attributes(mutagen_extractor(AUDIO / name))

    @pytest.mark.parametrize('attributes', [None, [], [(0, 205), (1, 3)]])
    def test_attributes_of_an_older_version_1_are_read_again(self, attributes: object, world: World):
        """It gave none to a file without tags, and never told that an MP3 is
        variable
        """
        world.file('song.mp3')

        report = world.shares(SharedDirectory(world.music, 'abcde', {'song.mp3': attributes}))

        assert (report.files, report.attributes) == (1, 0)
        assert world.index()[1]['song.mp3'].attributes is None

    def test_a_value_that_is_not_known(self, world: World):
        world.file('song.wav')
        world.shares(SharedDirectory(world.music, 'abcde', {'song.wav': [(1, 0), (4, 8000), (5, 0)]}))

        attributes = decode_attributes(world.index()[1]['song.wav'].attributes)
        assert (attributes.duration, attributes.sample_rate, attributes.bit_depth) == (None, 8000, None)

    def test_a_file_that_changed_is_read_again(self, world: World):
        file = world.file('song.mp3')
        share = SharedDirectory(world.music, 'abcde', {'song.mp3': [(0, 128), (1, 15), (2, 0)]})
        os.utime(file, (1, 1))

        assert (world.shares(share).files, world.index()[1]['song.mp3'].attributes) == (1, None)

    def test_a_file_that_is_gone(self, world: World):
        world.file('here')
        report = world.shares(SharedDirectory(world.music, 'abcde', {'here': [], 'gone': []}))

        assert report.files == 1
        assert report.skipped == (f"file {str(world.music / 'gone')!r} : it is not there any more",)

    def test_a_path_out_of_the_share(self, world: World):
        world.file('here')
        (world.root / 'secret').write_text('secret')
        share = SharedDirectory(world.music, 'abcde', {'here': []})
        [item] = share.items
        for subdir, name in (('..', 'secret'), (str(world.root), 'secret'), ('', '../secret')):
            item.subdir, item.filename = subdir, name

            report = world.shares(share, force=True)

            assert report.files == 0
            shutil.rmtree(world.root / 'data')
            assert 'it is not in the shared directory' in report.skipped[0]

    @pytest.mark.skipif(sys.platform == 'win32', reason="making links needs rights there")
    @pytest.mark.parametrize('follow', [False, True])
    def test_a_link(self, follow: bool, world: World):
        """The same as a scan does with it"""
        (world.root / 'other').write_text('x')
        (world.music / 'link').symlink_to(world.root / 'other')
        world.config = replace(world.config, shares=replace(world.config.shares, follow_symlinks=follow))

        report = world.shares(SharedDirectory(world.music, 'abcde', {'link': []}))

        assert (report.files, len(report.skipped)) == ((1, 0) if follow else (0, 1))

    @pytest.mark.skipif(sys.platform == 'win32', reason="a backslash separates there")
    def test_two_folders_with_one_name_for_others(self, world: World):
        """Only one of them can be found by that name, the one of a scan"""
        world.file('a\\b/one.mp3')
        world.file('a_b/two.mp3')
        world.file('c\\d')
        world.file('c_d')

        report = world.shares(
            SharedDirectory(world.music, 'abcde', {'a\\b/one.mp3': [], 'a_b/two.mp3': [], 'c\\d': [], 'c_d': []})
        )

        files = world.index()[1]
        assert sorted(files) == ['a_b\\two.mp3', 'c_d']
        assert all(local_path(world.music, file).exists() for file in files.values())
        assert report.files == 2
        assert all('there is another one that others see as' in text for text in report.skipped)
        assert len(report.skipped) == 2

    def test_what_a_scan_does_not_share(self, world: World):
        for name in ('Thumbs.db', 'inner/song', 'private/song', 'here'):
            world.file(name)

        directories = (
            SharedDirectoryConfig(world.music, exclude=(world.music / 'private',)),
            SharedDirectoryConfig(world.music / 'inner'),
        )
        world.config = replace(world.config, shares=SharesConfig(directories))
        names = ('Thumbs.db', 'inner/song', 'private/song', 'here')

        report = world.shares(SharedDirectory(world.music, 'abcde', {name: [] for name in names}))

        assert list(world.index()[1]) == ['here']
        assert ['shared itself' in text or 'excluded' in text or 'matches' in text for text in report.skipped] == [
            True
        ] * 3

    def test_a_file_that_version_1_did_not_have(self, world: World):
        """It is for the scan"""
        world.file('here')
        world.file('new')

        assert world.shares(SharedDirectory(world.music, 'abcde', {'here': []})).files == 1

    def test_not_every_file_is_named(self, monkeypatch: pytest.MonkeyPatch, world: World):
        monkeypatch.setattr(_data, 'MAX_TOLD', 2)

        report = world.shares(SharedDirectory(world.music, 'abcde', {name: [] for name in 'abcde'}))

        assert len(report.skipped) == 3
        assert report.skipped[-1] == f"share {world.music} : 3 more files that are not taken over"

    @pytest.mark.skipif(sys.platform == 'win32', reason="a backslash separates there")
    def test_a_name_that_others_see_in_another_way(self, world: World):
        world.file('a\\b/c\\d.mp3')
        world.shares(SharedDirectory(world.music, 'abcde', {'a\\b/c\\d.mp3': [(2, 1)]}))

        file = world.index()[1]['a_b\\c_d.mp3']
        assert (file.local_folder, file.local_name) == ('a\\b', 'c\\d.mp3')
        assert file.attributes

    def test_many_files(self, world: World):
        names = [f'{number % 7}/{number}.mp3' for number in range(1201)]
        for name in names:
            world.file(name)

        report = world.shares(
            SharedDirectory(
                world.music, 'abcde', {name: [(1, number + 1), (2, 1)] for number, name in enumerate(names)}
            )
        )

        assert (report.files, report.attributes) == (1201, 1201)
        files = world.index()[1]
        for number, name in enumerate(names):
            assert decode_attributes(files[name.replace('/', '\\')].attributes).duration == number + 1

    def test_a_directory_that_is_not_there_keeps_its_name(self, world: World):
        world.file('a')
        share = SharedDirectory(world.music, 'abcde', {'a': []})
        shutil.rmtree(world.music)

        report = world.shares(share)

        assert (report.shares, report.files, len(report.skipped)) == (1, 0, 1)
        assert world.index()[0][0].default_name == '@@abcde'

        # When its disk is back
        world.music.mkdir()
        world.file('a')
        assert world.shares(share, force=True).files == 1
        assert world.index()[0][0].default_name == '@@abcde'

    def test_a_directory_that_is_not_in_the_configuration(self, world: World):
        other = world.root / 'other'
        other.mkdir()

        report = world.shares(SharedDirectory(other, 'abcde', {}))

        assert (report.shares, report.skipped) == (0, (f"share {other} : it is not in the configuration",))
        assert world.index()[0] == ()

    @pytest.mark.parametrize('alias', ['ABCDE', '', 'a\\b', 'a/b'])
    def test_a_name_that_cannot_be_used(self, alias: str, world: World):
        """Before 1.7.4 two directories could have the same alias"""
        other = world.root / 'other'
        other.mkdir()
        directories = (SharedDirectoryConfig(world.music), SharedDirectoryConfig(other))
        world.config = replace(world.config, shares=SharesConfig(directories))

        report = world.shares(SharedDirectory(world.music, 'abcde', {}), SharedDirectory(other, alias, {}))

        assert [share.default_name for share in world.index()[0]] == ['@@abcde', None]
        assert (report.shares, len(report.skipped)) == (2, 1)

    @pytest.mark.parametrize('alias', [None, 'Other', '@@inner'])
    def test_a_share_in_another_one(self, alias: str | None, world: World):
        """Its name begins with the name of the other one, except with an
        alias
        """
        inner = world.music / 'Album'
        inner.mkdir()
        directories = (SharedDirectoryConfig(inner, alias=alias), SharedDirectoryConfig(world.music))
        world.config = replace(world.config, shares=SharesConfig(directories))

        report = world.shares(SharedDirectory(inner, 'inner', {}), SharedDirectory(world.music, 'outer', {}))

        if alias is None:
            assert len(report.skipped) == 1
            assert repr('@@outer\\Album') in report.skipped[0]
            assert "give it the alias '@@inner'" in report.skipped[0]

        else:
            assert report.skipped == ()

    @pytest.mark.parametrize('first', [False, True])
    def test_a_name_that_is_the_alias_of_another(self, first: bool, world: World):
        """The client would not start with both"""
        other = world.root / 'other'
        other.mkdir()
        directories = (SharedDirectoryConfig(world.music), SharedDirectoryConfig(other, alias='@@ABCDE'))
        world.config = replace(world.config, shares=SharesConfig(directories[::-1] if first else directories))

        report = world.shares(SharedDirectory(world.music, 'abcde', {}))

        [share] = world.index()[0]
        assert (share.default_name, len(report.skipped)) == (None, 1)
        assert "'@@abcde' cannot be used" in report.skipped[0]
        plan_layout(world.config.shares.directories, {}, None)

    @pytest.mark.parametrize('stopped', ['add_share', 'set_default_names', 'store_files', 'set_mount', 'forget_rules'])
    @pytest.mark.parametrize('after', [False, True])
    def test_a_stop(self, stopped: str, after: bool, monkeypatch: pytest.MonkeyPatch, world: World):
        """Doing it again gives the same as when it was not stopped"""
        monkeypatch.setattr(_data, 'CHUNK', 1)
        for name in 'abc':
            world.file(f'{name}/{name}')

        share = SharedDirectory(world.music, 'abcde', {f'{name}/{name}': [(1, 5), (2, 1)] for name in 'abc'})
        call = getattr(SharesIndex, stopped)
        times = 0

        async def stop(self: SharesIndex, *args: Any) -> Any:
            nonlocal times
            times += 1
            if stopped == 'store_files' and times < 2:
                return await call(self, *args)

            if after:
                await call(self, *args)

            raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(SharesIndex, stopped, stop)
            with pytest.raises(Crash):
                world.shares(share)

        [*unfinished] = world.index()[0]
        if unfinished and not (stopped == 'forget_rules' and after):
            # The client scans it, whatever the setting for that is
            assert unfinished[0].scanned_with == _data.UNFINISHED

        world.shares(share, force=True)

        shares, files = world.index()
        assert [(share.default_name, share.scanned_with) for share in shares] == [('@@abcde', None)]
        assert sorted(files) == ['a\\a', 'b\\b', 'c\\c']
        assert all(file.attributes for file in files.values())

    @pytest.mark.parametrize('what', ['folder', 'entry'])
    def test_a_part_that_cannot_be_read(self, what: str, monkeypatch: pytest.MonkeyPatch, world: World):
        """The share is not finished: the client or a next import reads it"""
        for name in ('a/a', 'b/b'):
            world.file(name)

        share = SharedDirectory(world.music, 'abcde', {name: [(1, 5), (2, 1)] for name in ('a/a', 'b/b')})
        denied = PermissionError(errno.EACCES, 'denied')
        read, read_entry = walk_module._read, walk_module._Walker._read_entry

        def read_folder(path: Path) -> list[os.DirEntry[str]]:
            if path.name == 'b':
                raise denied

            return read(path)

        def look(self: Any, folder: Any, entry: os.DirEntry[str], *args: Any) -> None:
            if entry.name == 'b':
                raise denied

            read_entry(self, folder, entry, *args)

        with monkeypatch.context() as patch:
            if what == 'folder':
                patch.setattr(walk_module, '_read', read_folder)
            else:
                patch.setattr(walk_module._Walker, '_read_entry', look)

            report = world.shares(share)

        [stored], files = world.index()
        assert (sorted(files), stored.scanned_with) == (['a\\a'], _data.UNFINISHED)
        assert any('1 files or folders in it cannot be read' in text for text in report.skipped)

        report = world.shares(share, force=True)

        [stored], files = world.index()
        assert (sorted(files), stored.scanned_with) == (['a\\a', 'b\\b'], None)
        assert (stored.default_name, report.skipped) == ('@@abcde', ())

    def test_what_is_left_out_on_purpose_is_no_reason_to_look_again(self, world: World):
        for name in ('a', 'b.txt'):
            world.file(name)

        shares = replace(world.config.shares, exclude=ExcludeRules(names=('*.txt',)))
        world.config = replace(world.config, shares=shares)
        world.shares(SharedDirectory(world.music, 'abcde', {'a': [], 'b.txt': [], 'gone': []}))

        assert world.index()[0][0].scanned_with is None

    def test_a_large_folder_is_stored_in_pieces(self, monkeypatch: pytest.MonkeyPatch, world: World):
        monkeypatch.setattr(_data, 'CHUNK', 3)
        names = [f'{number:02}' for number in range(10)]
        for name in names:
            world.file(name)

        store = SharesIndex.store_files
        sizes: list[int] = []

        async def counted(self: SharesIndex, share_id: int, generation: int, files: Any) -> Any:
            sizes.append(len(files))
            return await store(self, share_id, generation, files)

        monkeypatch.setattr(SharesIndex, 'store_files', counted)
        world.shares(SharedDirectory(world.music, 'abcde', {name: [] for name in names}))

        assert sizes == [3, 3, 3, 1]
        assert sorted(world.index()[1]) == names

    def test_an_application_with_its_own_attributes(self, world: World):
        """They would be replaced, which is not for the import to do"""

        async def use(database: Database) -> None:
            index = SharesIndex(database)
            await index.open()
            await index.use_extractor('mine')

        world.ask(use)
        world.file('a')

        report = world.shares(SharedDirectory(world.music, 'abcde', {'a': [(2, 1)]}))

        assert (report.files, report.attributes, len(report.skipped)) == (1, 0, 1)


class TestTransfers:
    @pytest.mark.parametrize('state', ['VIRGIN', 'QUEUED', 'INITIALIZING', 'INCOMPLETE', 'DOWNLOADING', 'PAUSED'])
    def test_a_download_that_waits(self, state: str, world: World):
        row, report = world.one(state, filesize=10)

        assert row.state is (TransferState.PAUSED if state == 'PAUSED' else TransferState.QUEUED)
        assert (row.direction, row.username, row.remote_path) == (TransferDirection.DOWNLOAD, 'alice', REMOTE)
        assert (row.size, row.local_path, row.incomplete_path, row.finished_at) == (10, None, None, None)
        assert report == ImportReport(shares=0, files=0, attributes=0, transfers=1, resumed=0, skipped=())

    @pytest.mark.parametrize('state', ['COMPLETE', 'FAILED', 'ABORTED'])
    @pytest.mark.parametrize('upload', [False, True])
    def test_a_transfer_that_is_over(self, state: str, upload: bool, world: World):
        path = world.downloads / 'song.mp3'
        row, _ = world.one(
            state,
            upload=upload,
            filesize=10,
            local_path=path,
            fail_reason='Cancelled',
            start_time=1700000000.5,
            complete_time=1700000001.5,
        )

        assert row.state is TransferState[state]
        assert row.bytes_transferred == (row.size if row.state is TransferState.COMPLETE else 0)
        assert row.direction is (TransferDirection.UPLOAD if upload else TransferDirection.DOWNLOAD)
        assert (row.size, row.local_path) == (10, str(path))
        assert (row.created_at, row.started_at, row.finished_at) == (1700000000.5, 1700000000.5, 1700000001.5)

    @pytest.mark.parametrize(
        ('reason', 'upload', 'failure'),
        [
            ('File not shared.', False, TransferFailure.FILE_NOT_SHARED),
            ('File read error.', False, TransferFailure.REMOTE_READ_ERROR),
            ('Cancelled', False, TransferFailure.REMOTE_REJECTED),
            ('File not shared.', True, TransferFailure.FILE_NOT_SHARED),
            ('File read error.', True, TransferFailure.LOCAL_IO_ERROR),
            (None, True, TransferFailure.INTERRUPTED),
        ],
    )
    def test_why_it_failed(self, reason: str | None, upload: bool, failure: TransferFailure, world: World):
        row, _ = world.one('FAILED', upload=upload, fail_reason=reason)

        assert row.failure is failure
        assert row.failure_remote_reason == (None if upload else reason)
        assert row.failure_message == (reason if upload else None)

    def test_a_download_that_failed_without_a_reason(self, world: World):
        """Version 1 tried those again"""
        row, _ = world.one('FAILED')

        assert (row.state, row.failure) == (TransferState.QUEUED, None)

    def test_the_part_that_was_received_is_kept(self, world: World):
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        row, report = world.one('INCOMPLETE', filesize=10, local_path=old)

        assert row.incomplete_path is not None
        partial = Path(row.incomplete_path)
        assert partial.parent == world.downloads / '.incomplete'
        install_id = dict(world.dump()[-1])['install_id']  # type: ignore[call-overload]
        assert partial.name == f'{install_id}-{row.id}-song.mp3'
        assert partial.read_bytes() == b'12345'
        assert not old.exists()
        assert (row.state, row.size, row.partial_size, row.local_path) == (TransferState.QUEUED, 10, 10, None)
        assert row.bytes_transferred == partial.stat().st_size > 0
        assert (report.resumed, report.skipped) == (1, ())

    @pytest.mark.parametrize('state', ['PAUSED', 'DOWNLOADING', 'FAILED'])
    def test_the_part_of_others_that_are_not_over(self, state: str, world: World):
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        # The number that was stored can be wrong, the file is not
        row, report = world.one(state, filesize=10, local_path=old, bytes_transfered=10)

        assert row.state is (TransferState.PAUSED if state == 'PAUSED' else TransferState.QUEUED)
        assert (report.resumed, old.exists()) == (1, False)

    def test_the_part_goes_to_another_disk(self, monkeypatch: pytest.MonkeyPatch, world: World):
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        def move(self: FileOps, source: Path, candidate: Path) -> None:
            raise OSError(errno.EXDEV, "another disk")

        monkeypatch.setattr(FileOps, 'replace', move)
        row, report = world.one('QUEUED', filesize=10, local_path=old)

        assert row.incomplete_path is not None
        assert (Path(row.incomplete_path).read_bytes(), old.exists(), report.resumed) == (b'12345', False, 1)

    @pytest.mark.parametrize('call', ['makedirs', 'replace', 'copy'])
    def test_the_part_cannot_be_moved(self, call: str, monkeypatch: pytest.MonkeyPatch, world: World):
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        def fail(self: FileOps, *paths: Path) -> None:
            if call == 'copy' and len(paths) == 2 and not paths[1].exists():
                paths[1].write_bytes(b'12')

            raise OSError(errno.EACCES, "no")

        def move(self: FileOps, source: Path, candidate: Path) -> None:
            raise OSError(errno.EXDEV, "another disk")

        if call == 'copy':
            monkeypatch.setattr(FileOps, 'replace', move)

        monkeypatch.setattr(FileOps, call, fail)
        row, report = world.one('QUEUED', filesize=10, local_path=old)

        assert (row.state, row.incomplete_path, row.partial_size) == (TransferState.QUEUED, None, None)
        assert (report.transfers, report.resumed, len(report.skipped)) == (1, 0, 1)
        assert old.read_bytes() == b'12345'
        incomplete = world.downloads / '.incomplete'
        assert not incomplete.exists() or list(incomplete.iterdir()) == []

    @pytest.mark.parametrize('how', ['replace', 'copy'])
    @pytest.mark.parametrize('crashed', ['before', 'during', 'after', 'stored', 'removed'])
    def test_a_crash_while_the_part_is_moved(
        self, how: str, crashed: str, monkeypatch: pytest.MonkeyPatch, world: World
    ):
        """The import is done again, and the download still has its part"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        original, unlink, write_through = getattr(FileOps, how), FileOps.unlink, TransferStore.write_through

        def another_disk(self: FileOps, source: Path, candidate: Path) -> None:
            raise OSError(errno.EXDEV, "another disk")

        def move(self: FileOps, source: Path, candidate: Path) -> None:
            if crashed == 'during' and how == 'copy':
                candidate.write_bytes(b'12')

            if crashed in ('before', 'during'):
                raise Crash

            original(self, source, candidate)
            if crashed == 'after':
                raise Crash

        async def store(self: TransferStore, row: StoredTransfer) -> None:
            await write_through(self, row)
            if crashed == 'stored' or (crashed == 'removed' and how == 'replace'):
                raise Crash

        def remove(self: FileOps, path: Path) -> None:
            unlink(self, path)
            raise Crash

        if how == 'copy':
            monkeypatch.setattr(FileOps, 'replace', another_disk)

        transfer = Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old)
        with monkeypatch.context() as patch:
            patch.setattr(FileOps, how, move)
            patch.setattr(FileOps, 'unlink', remove)
            patch.setattr(TransferStore, 'write_through', store)
            with pytest.raises(Crash):
                world.transfers(transfer)

        [row] = world.rows()
        assert row.incomplete_path is not None
        # Otherwise it has to be done again before the client starts
        assert Path(row.incomplete_path).exists() is not (how == 'replace' and crashed == 'after')

        report = world.transfers(transfer, force=True)

        [row] = world.rows()
        incomplete = world.downloads / '.incomplete'
        assert row.incomplete_path is not None
        assert (Path(row.incomplete_path).parent, row.partial_size) == (incomplete, 10)
        assert [file.read_bytes() for file in incomplete.iterdir()] == [b'12345']
        left = how == 'copy' and crashed == 'stored'
        assert old.exists() is left
        assert any(f'{old} can be an old copy' in text for text in report.skipped) is left

    @pytest.mark.parametrize('how', ['replace', 'copy'])
    def test_a_cancel_does_not_come_in_between(self, how: str, monkeypatch: pytest.MonkeyPatch, world: World):
        """As control-C does it: the part is moved and that is stored, or
        neither
        """
        for name in 'ab':
            (world.downloads / name).write_bytes(b'12345')

        move = getattr(FileOps, how)

        def another_disk(self: FileOps, source: Path, candidate: Path) -> None:
            raise OSError(errno.EXDEV, "another disk")

        def cancelled(self: FileOps, source: Path, candidate: Path) -> None:
            move(self, source, candidate)
            for task in asyncio.all_tasks():
                if task.get_coro().__name__ == '_import':  # type: ignore[union-attr]
                    task.cancel()

        monkeypatch.setattr(FileOps, 'replace', another_disk)
        monkeypatch.setattr(FileOps, how, cancelled)
        with pytest.raises(asyncio.CancelledError):
            world.transfers(
                *(
                    Transfer('alice', name, 'QUEUED', filesize=10, local_path=world.downloads / name, start_time=1.0)
                    for name in 'ab'
                )
            )

        places = [Path(row.incomplete_path or '') for row in world.rows()]
        assert [place.exists() for place in places] == [True, True]
        assert sorted(place.parent.name for place in places) == ['.incomplete', 'downloads']
        # Also not before the old name is gone
        assert len([place for place in world.downloads.iterdir() if place.is_file()]) == 1

    def test_a_part_that_is_gone(self, monkeypatch: pytest.MonkeyPatch, world: World):
        """Deleted between a crash and the next try"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        transfer = Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old)

        def crash(self: FileOps, source: Path, candidate: Path) -> None:
            raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(FileOps, 'replace', crash)
            with pytest.raises(Crash):
                world.transfers(transfer)

        old.unlink()
        report = world.transfers(transfer, force=True)

        [row] = world.rows()
        assert (row.state, row.incomplete_path, row.partial_size) == (TransferState.QUEUED, None, None)
        assert (report.resumed, len(report.skipped)) == (0, 1)
        assert 'it starts again' in report.skipped[0]

    def stopped(self, world: World, transfer: Transfer, how: str, *, moved: bool = True) -> None:
        """The import crashes when the part is moved, or just before it"""
        move = getattr(FileOps, how)

        def another_disk(self: FileOps, source: Path, candidate: Path) -> None:
            raise OSError(errno.EXDEV, "another disk")

        def crash(self: FileOps, source: Path, candidate: Path) -> None:
            if moved:
                move(self, source, candidate)

            raise Crash

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(FileOps, 'replace', another_disk)
            patch.setattr(FileOps, how, crash)
            with pytest.raises(Crash):
                world.transfers(transfer)

    def change(self, world: World, **changes: Any) -> None:
        download = replace(world.config.transfers.download, **changes)
        world.config = replace(world.config, transfers=replace(world.config.transfers, download=download))

    @pytest.mark.parametrize('changed', ['directory', 'name', 'nowhere', 'none'])
    @pytest.mark.parametrize('shares_only', [False, True])
    def test_other_settings_after_a_crash(self, changed: str, shares_only: bool, world: World):
        """The part is where the import that crashed has put it"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        transfer = Transfer('alice', 'a\\b\\so:ng.mp3', 'QUEUED', filesize=10, local_path=old)
        self.stopped(world, transfer, 'replace')
        [partial] = (world.downloads / '.incomplete').iterdir()
        if changed == 'directory':
            self.change(world, incomplete_directory=world.root / 'elsewhere')
        elif changed == 'name':
            self.change(world, portable_filenames=not world.config.transfers.download.portable_filenames)
        elif changed == 'nowhere':
            self.change(world, directory=None)

        report = world.shares(force=True) if shares_only else world.transfers(transfer, force=True)

        [row] = world.rows()
        assert (row.incomplete_path, row.partial_size) == (str(partial), 10)
        assert partial.read_bytes() == b'12345'
        assert (report.resumed, report.skipped) == (1, ())

    @pytest.mark.parametrize('there', [False, True])
    @pytest.mark.parametrize('noted', [False, True])
    def test_no_directory_after_a_crash(self, there: bool, noted: bool, world: World):
        """What cannot be moved now waits for an import that can move it, and
        the others are taken over
        """
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        transfer = Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old)

        async def no_note(self: Database, key: str, value: str | None) -> None:
            raise Crash

        if noted:
            self.stopped(world, transfer, 'replace', moved=False)
        else:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(Database, 'set_note', no_note)
                with pytest.raises(Crash):
                    world.transfers(transfer)

        if not there:
            old.unlink()

        with_directory = world.config
        self.change(world, directory=None, incomplete_directory=None)
        other = Transfer('bob', 'other', 'QUEUED', filesize=10)
        report = world.transfers(transfer, other, force=True)

        rows = {row.username: row for row in world.rows()}
        assert rows.keys() == {'alice', 'bob'}
        assert (report.transfers, report.resumed, len(report.skipped)) == (1, 0, 1)
        if there:
            assert (rows['alice'].incomplete_path, rows['alice'].partial_size) == (str(old), 10)
            assert 'no directory for unfinished downloads' in report.skipped[0]
        else:
            assert (rows['alice'].incomplete_path, rows['alice'].partial_size) == (None, None)
            assert 'it starts again' in report.skipped[0] and 'is gone' in report.skipped[0]

        world.config = with_directory
        report = world.transfers(transfer, other, force=True)

        assert report.resumed == there
        if there:
            [partial] = (world.downloads / '.incomplete').iterdir()
            assert partial.read_bytes() == b'12345'
            assert {row.incomplete_path for row in world.rows()} == {str(partial), None}

    @pytest.mark.parametrize('moved', [False, True])
    def test_another_directory_after_a_crash_while_copying(self, moved: bool, world: World):
        """The old file is still there, and nothing is left of the copy"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        transfer = Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old)
        self.stopped(world, transfer, 'copy', moved=moved)
        self.change(world, incomplete_directory=world.root / 'elsewhere')

        report = world.transfers(transfer, force=True)

        [row] = world.rows()
        assert row.incomplete_path is not None
        assert Path(row.incomplete_path).parent == world.root / 'elsewhere'
        assert Path(row.incomplete_path).read_bytes() == b'12345'
        assert list((world.downloads / '.incomplete').iterdir()) == []
        assert (old.exists(), report.resumed, report.skipped) == (False, 1, ())

    @pytest.mark.parametrize('left', [None, b'12'])
    def test_a_part_that_is_gone_from_both_places(self, left: bytes | None, world: World):
        """Or only half of the copy is there"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        transfer = Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old)
        self.stopped(world, transfer, 'copy')
        old.unlink()
        [partial] = (world.downloads / '.incomplete').iterdir()
        if left is None:
            partial.unlink()
        else:
            partial.write_bytes(left)

        for _ in range(2):
            report = world.transfers(transfer, force=True)

            [row] = world.rows()
            assert (row.state, row.incomplete_path, row.partial_size) == (TransferState.QUEUED, None, None)
            assert (report.resumed, len(report.skipped)) == (0, 1)

    def test_the_client_went_on_after_a_crash(self, world: World):
        """It has the part at another place, which is not changed"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        transfer = Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old)
        self.stopped(world, transfer, 'replace')
        [row] = world.rows()
        there = str(world.root / 'there')
        world.ask(lambda database: TransferStore(database).write_through(replace(row, incomplete_path=there)))

        report = world.transfers(transfer, force=True)

        assert [row.incomplete_path for row in world.rows()] == [there]
        assert (report.resumed, len(report.skipped)) == (0, 1)

    def test_a_part_that_goes_while_the_import_runs(self, monkeypatch: pytest.MonkeyPatch, world: World):
        """After it was looked at, before it is moved"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        insert = TransferStore.insert

        async def gone(self: TransferStore, row: StoredTransfer) -> StoredTransfer:
            old.unlink()
            return await insert(self, row)

        monkeypatch.setattr(TransferStore, 'insert', gone)
        row, report = world.one('QUEUED', filesize=10, local_path=old)

        assert (row.state, row.incomplete_path, row.partial_size) == (TransferState.QUEUED, None, None)
        assert (report.transfers, report.resumed, len(report.skipped)) == (1, 0, 1)

    @pytest.mark.parametrize('spelled', [False, True])
    def test_two_downloads_with_one_part(self, spelled: bool, world: World):
        """Nobody knows whose it is"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        again = old
        if spelled:
            try:
                (world.root / 'link').symlink_to(world.downloads, target_is_directory=True)
            except OSError:
                pytest.skip('no symbolic links here')

            again = world.root / 'link' / 'song.mp3'

        transfers = [
            Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old),
            Transfer('bob', REMOTE, 'INCOMPLETE', filesize=20, local_path=again),
        ]
        report = world.transfers(*transfers)

        rows = world.rows()
        assert [(row.state, row.incomplete_path, row.partial_size) for row in rows] == [
            (TransferState.QUEUED, None, None)
        ] * 2
        assert (report.transfers, report.resumed, len(report.skipped)) == (2, 0, 2)
        assert all('another download' in text for text in report.skipped)
        assert old.read_bytes() == b'12345'

        assert world.transfers(*transfers, force=True).resumed == 0

    @pytest.mark.parametrize('stored', [False, True])
    def test_a_part_that_is_the_finished_file_of_another(self, stored: bool, world: World):
        """Also when that one is in the database already"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        complete = Transfer('alice', REMOTE, 'COMPLETE', filesize=5, local_path=old)
        waiting = Transfer('bob', REMOTE, 'QUEUED', filesize=20, local_path=old)
        if stored:
            world.transfers(complete)
            report = world.transfers(waiting, force=True)
        else:
            report = world.transfers(complete, waiting)

        rows = {row.username: row for row in world.rows()}
        assert rows['alice'].local_path == str(old) and old.read_bytes() == b'12345'
        assert (rows['bob'].incomplete_path, report.resumed, len(report.skipped)) == (None, 0, 1)

    @pytest.mark.parametrize(('state', 'size'), [('ABORTED', 5), ('COMPLETE', 8)])
    def test_a_name_that_was_given_out_again(self, state: str, size: int, world: World):
        """The file of the one that is over is gone"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        report = world.transfers(
            Transfer('alice', REMOTE, state, filesize=size, local_path=old),
            Transfer('bob', REMOTE, 'QUEUED', filesize=20, local_path=old),
        )

        assert (report.resumed, report.skipped, old.exists()) == (1, (), False)

    def test_a_part_that_went_on_is_not_replaced(self, world: World):
        """The client ran after an import that was stopped"""
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')
        transfer = Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old)
        world.transfers(transfer)
        [row] = world.rows()
        assert row.incomplete_path is not None
        Path(row.incomplete_path).write_bytes(b'12345678')
        old.write_bytes(b'12345')

        report = world.transfers(transfer, force=True)

        assert (Path(row.incomplete_path).read_bytes(), old.read_bytes()) == (b'12345678', b'12345')
        assert (report.resumed, len(report.skipped)) == (0, 1)

    def test_the_old_name_cannot_be_removed(self, monkeypatch: pytest.MonkeyPatch, world: World):
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        def another_disk(self: FileOps, source: Path, candidate: Path) -> None:
            raise OSError(errno.EXDEV, "another disk")

        def fail(self: FileOps, path: Path) -> None:
            raise PermissionError(errno.EACCES, "no")

        monkeypatch.setattr(FileOps, 'replace', another_disk)
        monkeypatch.setattr(FileOps, 'unlink', fail)
        row, report = world.one('QUEUED', filesize=10, local_path=old)

        assert row.incomplete_path is not None
        assert Path(row.incomplete_path).parent == world.downloads / '.incomplete'
        assert (report.resumed, len(report.skipped)) == (1, 1)

    def test_a_download_of_which_the_file_is_whole(self, world: World):
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'1234567890')

        row, report = world.one('INCOMPLETE', filesize=10, local_path=old)

        assert (row.state, row.local_path, row.incomplete_path) == (TransferState.COMPLETE, str(old), None)
        assert (old.exists(), report.resumed) == (True, 0)

    @pytest.mark.parametrize('size', [3, None])
    def test_a_file_that_does_not_fit(self, size: int | None, world: World):
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        row, report = world.one('INCOMPLETE', filesize=size, local_path=old)

        assert (row.state, row.incomplete_path, old.exists()) == (TransferState.QUEUED, None, True)
        assert (report.transfers, len(report.skipped)) == (1, 1)

    def test_no_directory_for_downloads(self, world: World):
        world.config = replace(world.config, transfers=TransferConfig())
        old = world.downloads / 'song.mp3'
        old.write_bytes(b'12345')

        row, report = world.one('INCOMPLETE', filesize=10, local_path=old)

        assert (row.incomplete_path, old.exists(), len(report.skipped)) == (None, True, 1)

    def test_the_last_byte_was_sent_when_it_stopped(self, world: World):
        path = world.downloads / 'moved.mp3'
        row, _ = world.one('UPLOADING', upload=True, filesize=10, bytes_transfered=10, local_path=path)

        assert row.state is TransferState.COMPLETE

    @pytest.mark.parametrize(
        ('found', 'state', 'told'),
        [
            (None, TransferState.QUEUED, 0),
            (5, TransferState.QUEUED, 0),
            (10, TransferState.COMPLETE, 0),
            (11, TransferState.QUEUED, 1),
        ],
    )
    def test_the_file_tells_whether_a_download_is_whole(
        self, found: int | None, state: TransferState, told: int, world: World
    ):
        """Not what was counted"""
        path = world.downloads / 'song.mp3'
        if found is not None:
            path.write_bytes(bytes(found))

        row, report = world.one('DOWNLOADING', filesize=10, bytes_transfered=10, local_path=path)

        assert (row.state, row.incomplete_path is not None, len(report.skipped)) == (state, found == 5, told)
        assert path.exists() is (found in (10, 11))

    @pytest.mark.parametrize('sent', [0, 1])
    def test_an_upload_that_waits(self, sent: int, world: World):
        file = world.file('song.mp3')
        row, _ = world.one('QUEUED', upload=True, filesize=1, bytes_transfered=sent, local_path=file)

        assert (row.state, row.size, row.local_path) == (TransferState.QUEUED, 1, str(file))
        assert file.exists()

    @pytest.mark.parametrize('values', [{'filesize': 1}, {'local_path': Path(__file__)}])
    def test_an_upload_without_a_file(self, values: dict[str, Any], world: World):
        report = world.transfers(Transfer('alice', REMOTE, 'QUEUED', upload=True, **values))

        assert (report.transfers, len(report.skipped), world.rows()) == (0, 1, [])

    @pytest.mark.parametrize(
        ('name', 'values'),
        [('no state', {'state': 'UNSET'}), ('too large', {'state': 'COMPLETE', 'filesize': 2**63})],
    )
    def test_one_that_cannot_be_stored(self, name: str, values: dict[str, Any], world: World):
        report = world.transfers(Transfer('alice', name, **values), Transfer('alice', REMOTE, 'QUEUED'))

        assert (report.transfers, len(report.skipped)) == (1, 1)
        assert name in report.skipped[0]
        assert [row.remote_path for row in world.rows()] == [REMOTE]

    def test_they_are_in_the_order_that_they_began(self, world: World):
        world.transfers(
            *(Transfer('alice', f'{number}', 'COMPLETE', start_time=1700000000.0 + number) for number in (3, 1, 2))
        )

        assert [row.remote_path for row in world.rows()] == ['1', '2', '3']


class TestTwice:
    def both(self, world: World, **kwargs: Any) -> ImportReport:
        world.file('song.mp3')
        old = world.downloads / 'half.mp3'
        paths = world.root / 'shares_index', world.root / 'transfers'
        if not paths[0].exists():
            old.write_bytes(b'12345')
            write_shares(paths[0], SharedDirectory(world.music, 'abcde', {'song.mp3': [(2, 1)]}))
            write_transfers(paths[1], Transfer('alice', REMOTE, 'QUEUED', filesize=10, local_path=old))

        return import_v1_data(world.config, shares_cache=paths[0], transfers_cache=paths[1], **kwargs)

    def test_it_is_refused(self, world: World):
        first = self.both(world)
        before = world.dump()

        with pytest.raises(StoreError, match=r'force'):
            self.both(world)

        assert (first.shares, first.transfers, first.resumed) == (1, 1, 1)
        assert world.dump() == before

    def test_forced_it_changes_nothing(self, world: World):
        self.both(world)
        before = world.dump()

        report = self.both(world, force=True)

        assert (report.shares, report.files, report.transfers, report.resumed) == (0, 0, 0, 0)
        assert all(text.endswith("it is there already") for text in report.skipped)
        assert len(report.skipped) == 2
        assert world.dump() == before

    def test_forced_it_adds_what_is_missing(self, world: World):
        world.transfers(Transfer('alice', 'one', 'ABORTED'))
        with pytest.raises(StoreError):
            world.transfers(Transfer('alice', 'two', 'QUEUED'))

        report = world.transfers(
            Transfer('alice', 'one', 'QUEUED'),
            Transfer('alice', 'two', 'QUEUED'),
            Transfer('alice', 'one', 'QUEUED', upload=True, filesize=1, local_path=world.file('a')),
            force=True,
        )

        assert report.transfers == 2
        assert {(row.remote_path, row.direction.value, row.state.value) for row in world.rows()} == {
            ('one', 'download', 'aborted'),
            ('two', 'download', 'queued'),
            ('one', 'upload', 'queued'),
        }

    def test_the_client_runs(self, world: World):
        async def try_it(database: Database) -> None:
            with pytest.raises(DataDirLockedError):
                await asyncio.to_thread(world.transfers, Transfer('alice', REMOTE, 'QUEUED'))

        world.ask(try_it)


class TestCalling:
    async def test_in_an_event_loop(self, world: World):
        with pytest.raises(RuntimeError, match=r'to_thread'):
            world.transfers(Transfer('alice', REMOTE, 'QUEUED'))

        assert (await asyncio.to_thread(world.transfers, Transfer('alice', REMOTE, 'QUEUED'))).transfers == 1

    def test_without_a_data_directory(self, world: World):
        world.config = replace(world.config, data_dir=None)

        with pytest.raises(ValueError, match=r'data_dir'):
            world.transfers(Transfer('alice', REMOTE, 'QUEUED'))

    def test_without_files(self, world: World):
        with pytest.raises(ValueError, match=r'nothing to import'):
            import_v1_data(world.config)

    def test_the_command(self, world: World, capsys: pytest.CaptureFixture[str]):
        config = world.root / 'v2.json'
        config.write_text(json.dumps(world.config.to_dict()))
        world.file('song.mp3')
        shares = write_shares(
            world.root / 'shares_index', SharedDirectory(world.music, 'abcde', {'song.mp3': [(2, 1)], 'gone': []})
        )
        transfers = write_transfers(world.root / 'transfers', Transfer('alice', REMOTE, 'QUEUED'))
        arguments = ['data', '--config', str(config), '--shares', str(shares), '--transfers', str(transfers)]

        assert main(arguments) == 0
        output, errors = capsys.readouterr()
        assert output.splitlines() == [
            "shares : 1, with 1 files, 1 of them with attributes",
            "transfers : 1, 0 of them with a part of the file",
        ]
        assert 'gone' in errors

        assert main(arguments) == 2
        assert 'force' in capsys.readouterr().err
        assert main([*arguments, '--force']) == 0

    @pytest.mark.parametrize('content', [None, '{"nothing": 1}', 'text'])
    def test_the_command_without_a_configuration(
        self, content: str | None, world: World, capsys: pytest.CaptureFixture[str]
    ):
        config = world.root / 'v2.json'
        if content is not None:
            config.write_text(content)

        assert main(['data', '--config', str(config), '--transfers', 'transfers']) == 2
        assert 'v2.json' in capsys.readouterr().err


def test_every_name_that_is_allowed_is_used():
    """The list is what version 1 stores and not more, the share mode is only
    there because a pickle cannot be read without it
    """
    assert {name for _, name in _caches.ALLOWED} == {
        'SharedDirectory',
        'SharedItem',
        'DirectoryShareMode',
        'Transfer',
        'TransferDirection',
        'TransferState.State',
        'getattr',
    }
    assert [mode.value for mode in _caches._ShareMode] == [mode.value for mode in DirectoryShareMode]
