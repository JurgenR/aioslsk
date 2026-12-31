"""The shared directories, with the real index"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
import sys

import pytest
import pytest_asyncio

from aioslsk._core.session import SessionInfo
from aioslsk._core.shares import catalog
from aioslsk._core.shares.catalog import Catalog, VisibleShares, excluded_files
from aioslsk._core.shares.component import SharedDirectories
from aioslsk._core.shares.exclude import Exclusions
from aioslsk._core.shares.layout import local_path
from aioslsk._model.config import (
    Config,
    Credentials,
    DownloadConfig,
    ExcludeRules,
    SharedDirectoryConfig,
    SharesConfig,
    TransferConfig,
    UsersConfig,
)
from aioslsk._model.enums import BlockFlag, ShareAccess
from aioslsk._model.errors import ShareError
from aioslsk._store.db import Database
from aioslsk._store.search_query import SearchQuery
from aioslsk._store.shares_index import ScannedFile, ShareCounts, SharesIndex, StoredFile
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from tests.unit.core.wire import Wire
from tests.waiting import eventually, let_the_loop_run

INFO = SessionInfo('me', 'hello', '127.0.0.1')
FRIEND = 'alice'
STRANGER = 'bob'


def shared(path: str, **fields) -> SharedDirectoryConfig:
    return SharedDirectoryConfig(path, **fields)


def absolute(path: str) -> Path:
    return Path(path).absolute()


class Harness:
    def __init__(self, database: Database, scope: TaskScope, clock: ManualClock) -> None:
        self.scope = scope
        self.clock = clock
        self.config = Config(Credentials('me', 'x'), users=UsersConfig(friends=frozenset({FRIEND})))
        self.link = Wire(clock, scope).link
        self.index = SharesIndex(database)
        self.shares = self.make()

    def make(self) -> Catalog:
        self.component = SharedDirectories(
            self.index,
            self.link,
            ConfigView(lambda: self.config.shares),
            ConfigView(lambda: self.config.users),
            ConfigView(lambda: self.config.transfers.download),
            ConfigView(lambda: self.config.search),
            lambda path: None,
            lambda event: None,
            self.scope,
            self.clock,
            login='me',
        )
        self.queries = self.component.queries
        catalog = self.component.catalog
        catalog.set_rescan_listener(lambda ids: None)
        return catalog

    async def open(self, *directories: SharedDirectoryConfig, **fields) -> None:
        self.config = replace(self.config, shares=SharesConfig(directories, **fields))
        self.to_scan = await self.shares.open()
        await self.settle()

    async def settle(self) -> None:
        await eventually(lambda: len(self.scope) == 0)

    def change(self, *directories: SharedDirectoryConfig, **fields) -> None:
        self.apply(replace(self.config, shares=SharesConfig(directories, **fields)))

    def apply(self, new: Config) -> None:
        old, self.config = self.config, new
        self.shares.config_changed(old, new)

    async def id_of(self, path: str) -> int:
        return next(share.id for share in await self.index.shares() if Path(share.path) == absolute(path))

    async def add(self, share: str, *paths: str, may_wait: bool = False) -> None:
        files = []
        for path in paths:
            folder, _, name = path.rpartition('\\')
            files.append(ScannedFile(folder, name, 10, 1))

        share_id = await self.id_of(share)
        generation = await self.index.next_generation(share_id)
        assert generation is not None
        assert await self.index.store_files(share_id, generation, files) is not None
        await self.shares.refresh_counts(may_wait=may_wait)

    async def mark_scanned(self, share_id: int) -> None:
        generation = await self.index.next_generation(share_id)
        assert generation is not None
        assert await self.index.set_scanned(share_id, generation, 1, self.shares.plan.targets[share_id].fingerprint)

    def finds(self, remote_path: str, username: str = STRANGER) -> bool:
        return self.shares.resolve(remote_path, username) is not None


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(ConfigView.fixed(tmp_path / 'data'))
    await database.open()
    yield database
    await database.close()


@pytest.fixture
def h(database: Database, scope: TaskScope, clock: ManualClock) -> Harness:
    return Harness(database, scope, clock)


def names(shares: Catalog) -> list[str]:
    return [root.name for root in shares.plan.roots]


class TestDirectories:
    async def test_the_plan_is_stable_until_the_layout_changes(self, h: Harness):
        await h.open(shared('/Music'), shared('/Video'))
        plan = h.shares.plan
        await h.add('/Music', 'song')
        h.apply(replace(h.config, users=UsersConfig()))
        assert h.shares.plan is plan

        h.change(shared('/Music', alias='Tunes'), shared('/Video'))
        assert h.shares.plan is not plan
        assert plan.remote_root('Music\\song') is not None
        assert not h.finds('Music\\song')
        assert h.finds('Tunes\\song')
        await h.settle()

    async def test_a_name_stays_after_a_restart(self, h: Harness):
        await h.open(shared('/b/Music'))

        h.shares = h.make()
        await h.open(shared('/a/Music'), shared('/b/Music'))

        assert names(h.shares) == ['Music2', 'Music']
        h.shares = h.make()
        await h.open(shared('/a/Music'))
        assert names(h.shares) == ['Music2']

    async def test_a_name_comes_back_when_the_alias_goes(self, h: Harness):
        await h.open(shared('/a/Music'), shared('/b/Music'))
        h.change(shared('/a/Music'), shared('/b/Music', alias='Other'))
        await h.settle()
        h.change(shared('/b/Music'))
        await h.settle()

        assert names(h.shares) == ['Music2']

    async def test_an_alias_that_is_in_use(self, h: Harness):
        await h.open(shared('/b/Music'))
        config = replace(h.config, shares=SharesConfig((shared('/a', alias='music'), shared('/b/Music'))))

        with pytest.raises(ShareError):
            h.shares.check_config(config)

        h.config, h.shares = config, h.make()
        with pytest.raises(ShareError):
            await h.shares.open()

    async def test_one_that_is_removed_is_gone_at_once(self, h: Harness):
        await h.open(shared('/a'), shared('/b'))
        await h.add('/a', 'song')

        h.change(shared('/b'))

        assert not h.finds('a\\song')
        assert h.shares.counts() == ShareCounts(0, 0, 0)
        await h.settle()
        assert [Path(share.path) for share in await h.index.shares()] == [absolute('/b')]

    async def test_one_that_was_removed_while_stopped(self, h: Harness):
        await h.open(shared('/a'), shared('/b'))

        h.shares = h.make()
        await h.open(shared('/b'))

        assert [Path(share.path) for share in await h.index.shares()] == [absolute('/b')]

    async def test_one_that_stays_keeps_its_files(self, h: Harness):
        await h.open(shared('/a'))
        await h.add('/a', 'song')

        h.change(shared('/b'), shared('/a', alias='x', access=ShareAccess.FRIENDS))
        await h.settle()

        assert h.finds('x\\song', FRIEND)

    async def test_one_that_comes_back_while_it_is_removed(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        await h.open(shared('/a'))
        await h.add('/a', 'song')
        started, go_on = asyncio.Event(), asyncio.Event()
        remove_share = h.index.remove_share

        async def slow(share_id: int) -> None:
            started.set()
            await go_on.wait()
            await remove_share(share_id)

        monkeypatch.setattr(h.index, 'remove_share', slow)
        h.change()
        await started.wait()
        h.change(shared('/a'))
        go_on.set()
        await h.settle()

        assert not h.finds('a\\song')
        await h.add('/a', 'new')
        assert h.finds('a\\new')

    async def test_a_change_while_it_opens(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        started, go_on = asyncio.Event(), asyncio.Event()
        add_share = h.index.add_share

        async def slow(path: str) -> int:
            started.set()
            await go_on.wait()
            return await add_share(path)

        monkeypatch.setattr(h.index, 'add_share', slow)
        h.config = replace(h.config, shares=SharesConfig((shared('/a'), shared('/b'))))
        opening = asyncio.ensure_future(h.shares.open())
        await started.wait()
        h.change(shared('/b'), shared('/c'))
        go_on.set()
        await opening
        await h.settle()

        assert {Path(share.path) for share in await h.index.shares()} == {absolute('/b'), absolute('/c')}
        assert len(h.shares.anonymous_view().open) == 2


class TestAccess:
    @pytest.fixture
    def directories(self) -> list[SharedDirectoryConfig]:
        return [
            shared('/all'),
            shared('/friends', access=ShareAccess.FRIENDS),
            shared('/listed', access=ShareAccess.USERS, users=frozenset({'carol'})),
        ]

    @pytest.mark.parametrize(
        'username, expected',
        [
            (None, {'/all'}),
            (STRANGER, {'/all'}),
            (FRIEND, {'/all', '/friends'}),
            ('carol', {'/all', '/listed'}),
        ],
    )
    async def test_what_a_user_sees(
        self, h: Harness, directories: list[SharedDirectoryConfig], username: str | None, expected: set[str]
    ):
        await h.open(*directories)
        ids = {await h.id_of(path) for path in expected}
        everything = {await h.id_of(path) for path in ('/all', '/friends', '/listed')}

        def view() -> VisibleShares:
            return h.shares.anonymous_view() if username is None else h.shares.view_for(username)

        assert view() == VisibleShares(frozenset(ids))

        h.change(*directories, reveal_locked=True)
        assert view() == VisibleShares(frozenset(ids), frozenset(everything - ids))

    async def test_a_blocked_user_sees_nothing(self, h: Harness, directories: list[SharedDirectoryConfig]):
        await h.open(*directories, reveal_locked=True)
        h.apply(replace(h.config, users=UsersConfig(blocked={STRANGER: BlockFlag.SHARES, 'x': BlockFlag.UPLOADS})))

        assert h.shares.view_for(STRANGER) == VisibleShares()
        assert h.shares.view_for('x').open

    async def test_a_change_of_access_counts_at_once(self, h: Harness, directories: list[SharedDirectoryConfig]):
        await h.open(*directories)
        await h.add('/friends', 'song')
        assert h.finds('friends\\song', FRIEND)
        revision = h.shares.revision

        h.apply(replace(h.config, users=UsersConfig()))

        assert not h.finds('friends\\song', FRIEND)
        assert h.shares.revision > revision

    async def test_a_change_of_something_else(self, h: Harness, directories: list[SharedDirectoryConfig]):
        await h.open(*directories)
        revision = h.shares.revision

        h.apply(replace(h.config, credentials=Credentials('me', 'y')))

        assert h.shares.revision == revision


class TestResolving:
    async def test_where_the_file_is(self, h: Harness):
        await h.open(shared('/srv/Music'))
        share_id = await h.id_of('/srv/Music')
        files = [
            ScannedFile('', 'song', 10, 1),
            ScannedFile('a\\b', 'song', 10, 1),
            ScannedFile('c_d', 'e_f', 10, 1, local_folder='c-d', local_name='e-f'),
        ]
        await h.index.store_files(share_id, 1, files)

        def local(remote_path: str) -> Path | None:
            located = h.shares.resolve(remote_path, STRANGER)
            return None if located is None else located.local_path

        assert local('Music\\song') == absolute('/srv/Music') / 'song'
        assert local('Music\\a\\b\\song') == absolute('/srv/Music') / 'a' / 'b' / 'song'
        assert local('Music\\c_d\\e_f') == absolute('/srv/Music') / 'c-d' / 'e-f'
        assert local('Music') is None

    @pytest.mark.skipif(sys.platform == 'win32', reason="a backslash separates there")
    async def test_a_backslash_in_the_names_on_disk(self, h: Harness):
        await h.open(shared('/m'))
        file = ScannedFile('a_b\\c', 'd_e', 10, 1, local_folder='a\\b/c', local_name='d\\e')
        await h.index.store_files(await h.id_of('/m'), 1, [file])

        located = h.shares.resolve('m\\a_b\\c\\d_e', STRANGER)

        assert located is not None and located.local_path == Path('/m/a\\b/c/d\\e')

    async def test_what_is_not_there(self, h: Harness):
        await h.open(shared('/srv/Music'))
        await h.add('/srv/Music', 'song')

        def local(remote_path: str) -> object:
            return h.shares.resolve(remote_path, STRANGER)

        assert local('music\\song') is None
        assert local('Other\\song') is None


class TestRescanning:
    @pytest.fixture
    def asked(self, h: Harness) -> list[frozenset[int]]:
        asked: list[frozenset[int]] = []
        h.shares.set_rescan_listener(asked.append)
        return asked

    async def test_what_the_start_has_to_scan(self, h: Harness, asked: list[frozenset[int]]):
        await h.open(shared('/a'), follow_symlinks=False)
        first = await h.id_of('/a')
        assert h.to_scan == {first}

        # Never scanned to the end, but not new either
        h.shares = h.make()
        await h.open(shared('/a'), shared('/b'), follow_symlinks=False)
        assert h.to_scan == {await h.id_of('/b')}

        await h.mark_scanned(first)
        h.shares = h.make()
        await h.open(shared('/a', alias='x'), shared('/b'), follow_symlinks=False)
        assert h.to_scan == frozenset()

        h.shares = h.make()
        await h.open(shared('/a', exclude=('/a/x',)), shared('/b'), follow_symlinks=False)
        assert h.to_scan == {first}
        assert asked == []

    async def test_what_does_not_change_the_files(self, h: Harness, asked: list[frozenset[int]]):
        await h.open(shared('/a'))

        h.change(shared('/a', alias='x', access=ShareAccess.FRIENDS), reveal_locked=True)
        await h.settle()

        assert asked == []

    async def test_a_new_directory(self, h: Harness, asked: list[frozenset[int]]):
        await h.open(shared('/a'), follow_symlinks=False)

        h.change(shared('/a'), shared('/b'), follow_symlinks=False)
        await h.settle()

        assert asked == [{await h.id_of('/b')}]

    async def test_the_others_when_a_link_can_lead_to_the_new_one(self, h: Harness, asked: list[frozenset[int]]):
        await h.open(shared('/a'))

        h.change(shared('/a'), shared('/b'))
        await h.settle()

        assert asked == [{await h.id_of('/a'), await h.id_of('/b')}]

    async def test_other_rules_refuse_what_a_scan_found(self, h: Harness, asked: list[frozenset[int]]):
        await h.open(shared('/a'))
        share_id = await h.id_of('/a')
        generation = await h.index.next_generation(share_id)
        assert generation is not None

        h.change(shared('/a', exclude=('/a/x',)))
        await h.settle()

        assert asked == [{share_id}]
        assert await h.index.store_files(share_id, generation, [ScannedFile('x', 'y', 1, 1)]) is None

    async def test_another_directory_for_the_unfinished_downloads(self, h: Harness, asked: list[frozenset[int]]):
        await h.open(shared('/a'))

        h.apply(replace(h.config, transfers=TransferConfig(DownloadConfig('/a'))))
        await h.settle()

        assert asked == [{await h.id_of('/a')}]


class TestBeforeTheIndexIsUpToDate:
    """A change that shares less counts at once, also for what is asked while
    the index still has the files of before
    """

    @pytest.fixture
    def held(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
        """Nothing is taken out of the index until this is set"""
        go_on = asyncio.Event()
        remove_files, remove_folder = h.index.remove_files, h.index.remove_folder

        async def files(*args) -> int | None:
            await go_on.wait()
            return await remove_files(*args)

        async def folder(*args) -> None:
            await go_on.wait()
            await remove_folder(*args)

        monkeypatch.setattr(h.index, 'remove_files', files)
        monkeypatch.setattr(h.index, 'remove_folder', folder)
        return go_on

    async def seen(self, h: Harness) -> int:
        found = await h.queries.search('mp3', h.shares.view_for(STRANGER), 10)
        return len(found.files) + len(found.locked)

    @pytest.mark.parametrize('kind', ['directory', 'names', 'paths', 'incomplete', 'nested'])
    async def test_what_is_not_shared_any_more(self, h: Harness, held: asyncio.Event, kind: str):
        await h.open(shared('/a'))
        await h.add('/a', 'x\\secret.mp3', 'open.mp3')
        assert await self.seen(h) == 2

        match kind:
            case 'directory':
                h.change(shared('/a', exclude=('/a/x',)))

            case 'names':
                h.change(shared('/a'), exclude=ExcludeRules(names=('x',)))

            case 'paths':
                h.change(shared('/a'), exclude=ExcludeRules(paths=('x/*.mp3',)))

            case 'incomplete':
                h.apply(replace(h.config, transfers=TransferConfig(DownloadConfig(incomplete_directory='/a/x'))))

            case _:
                h.change(shared('/a'), shared('/a/x', alias='Private', access=ShareAccess.FRIENDS))

        for _ in range(2):
            assert (h.finds('a\\x\\secret.mp3'), h.finds('a\\open.mp3')) == (False, True)
            assert await self.seen(h) == 0
            await let_the_loop_run(200)

        held.set()
        await h.settle()

        assert (h.finds('a\\x\\secret.mp3'), h.finds('a\\open.mp3')) == (False, True)
        assert await self.seen(h) == 1

    async def test_a_change_during_the_check(self, h: Harness, held: asyncio.Event):
        await h.open(shared('/a'))
        await h.add('/a', 'x\\1.mp3', 'y\\2.mp3', '3.mp3')
        h.change(shared('/a', exclude=('/a/x',)))
        await let_the_loop_run(200)

        h.change(shared('/a', exclude=('/a/y',)))
        assert await self.seen(h) == 0
        held.set()
        await h.settle()

        assert not h.finds('a\\y\\2.mp3')
        assert h.finds('a\\3.mp3')

    async def test_sharing_more_hides_nothing(self, h: Harness, held: asyncio.Event):
        await h.open(shared('/a', exclude=('/a/x',)))
        await h.settle()
        await h.add('/a', '1.mp3')

        h.change(shared('/a'))

        assert await self.seen(h) == 1
        await h.settle()

    async def test_a_check_that_is_stopped_after_a_part(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        await h.open(shared('/a'))
        await h.add('/a', 'x\\1.mp3', '2.mp3')
        remove_files, removed, go_on = h.index.remove_files, asyncio.Event(), asyncio.Event()

        async def slow(*args) -> int | None:
            count = await remove_files(*args)
            removed.set()
            await go_on.wait()
            return count

        monkeypatch.setattr(h.index, 'remove_files', slow)
        rules = h.shares.rules
        h.change(shared('/a', exclude=('/a/x',)))
        await removed.wait()
        worker = h.shares._worker
        assert worker is not None
        worker.cancel()
        go_on.set()
        await h.settle()

        assert h.shares.rules == rules + 2
        assert h.shares.counts_of(await h.id_of('/a')).files == 1


class TestNewRules:
    """What is excluded is gone before any scan"""

    async def test_another_data_directory(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        """The database was moved into a share while the client was stopped"""
        await h.open(shared('/a'))
        await h.add('/a', 'song', 'x\\1')
        share_id = await h.id_of('/a')
        await h.mark_scanned(share_id)

        monkeypatch.setattr(SharesIndex, 'data_directory', absolute('/a/x'))
        h.shares = h.make()
        await h.open(shared('/a'))

        assert h.to_scan == {share_id}
        assert h.finds('a\\song') and not h.finds('a\\x\\1')
        assert h.shares.counts().files == 1

    @pytest.mark.parametrize('kind', ['directory', 'names', 'incomplete'])
    async def test_what_is_excluded_is_gone(self, h: Harness, kind: str):
        await h.open(shared('/a'), shared('/b'))
        await h.add('/a', 'song', 'x\\1', 'x\\y\\2')
        await h.add('/b', 'x\\3')

        match kind:
            case 'directory':
                h.change(shared('/a', exclude=('/a/x',)), shared('/b'))

            case 'names':
                h.change(shared('/a'), shared('/b'), exclude=ExcludeRules(names=('x',)))

            case _:
                h.apply(replace(h.config, transfers=TransferConfig(DownloadConfig(incomplete_directory='/a/x'))))

        await h.shares.updated()

        assert h.finds('a\\song')
        assert not h.finds('a\\x\\1') and not h.finds('a\\x\\y\\2')
        assert h.finds('b\\x\\3') is (kind != 'names')
        assert h.shares.counts().files == (1 if kind == 'names' else 2)

    @pytest.mark.parametrize(
        'rules',
        [
            ExcludeRules(),
            ExcludeRules(names=('x', '*.nfo')),
            ExcludeRules(paths=('x/y', '**/deep/*.mp3')),
            ExcludeRules(hidden=False),
        ],
    )
    def test_the_same_as_for_each_file_by_itself(self, rules: ExcludeRules):
        directory = absolute('/a')
        folders = ['', 'x', 'x\\y', 'X\\y\\z', 'ok\\deep', '.git\\a', 'gone\\b', 'one\\file']
        names = ['1.mp3', '2.nfo', '.dot', 'x', 'Thumbs.db']
        files = [StoredFile(0, 1, folder, None, name, None, 1, 1, None) for folder in folders for name in names]
        # Names on disk that are not the ones that others see
        files.append(StoredFile(0, 1, 'x', 'local', '1.mp3', 'x', 1, 1, None))
        files.append(StoredFile(0, 1, 'ok', 'x', '1.mp3', None, 1, 1, None))
        files = [replace(file, id=number) for number, file in enumerate(files)]
        settings = SharedDirectoryConfig(directory, exclude=(directory / 'gone', directory / 'one' / 'file' / '1.mp3'))
        exclusions = Exclusions(rules, settings)

        def is_excluded(file: StoredFile) -> bool:
            return exclusions.why(local_path(directory, file).relative_to(directory).parts) is not None

        expected = [file.id for file in files if is_excluded(file)]
        assert excluded_files(exclusions, directory, files) == expected
        assert 0 < len(expected) < len(files)

    async def test_rules_that_changed_while_stopped(self, h: Harness):
        await h.open(shared('/a'))
        await h.add('/a', 'song', 'x\\1')
        share_id = await h.id_of('/a')
        await h.mark_scanned(share_id)

        h.shares = h.make()
        await h.open(shared('/a', exclude=('/a/x',)))

        assert h.finds('a\\song') and not h.finds('a\\x\\1')

    async def test_another_change_meanwhile(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(catalog, 'CHECK_FILES', 1)
        await h.open(shared('/a'), shared('/b'))
        await h.add('/a', 'song', 'x\\1', 'x\\2')
        read, changed = h.index.files, False

        async def change(*args, **kwargs):
            nonlocal changed
            files = await read(*args, **kwargs)
            if not changed:
                changed = True
                h.change(shared('/a', exclude=('/a/x',)), shared('/b', alias='c'))

            return files

        monkeypatch.setattr(h.index, 'files', change)
        h.change(shared('/a', exclude=('/a/x',)), shared('/b'))
        await h.shares.updated()

        assert names(h.shares) == ['a', 'c']
        assert h.finds('a\\song') and not h.finds('a\\x\\1') and not h.finds('a\\x\\2')

    async def test_a_reply_from_before_they_were_gone(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        await h.open(shared('/a'))
        await h.add('/a', 'song', 'x\\1')
        remove, started, go_on = h.index.remove_files, asyncio.Event(), asyncio.Event()

        async def slow(*args):
            started.set()
            await go_on.wait()
            return await remove(*args)

        monkeypatch.setattr(h.index, 'remove_files', slow)
        h.change(shared('/a', exclude=('/a/x',)))
        await started.wait()
        browse = await h.queries.shares_reply(STRANGER)
        found = await h.queries.find_files(SearchQuery.parse('1'), h.shares.view_for(STRANGER), 10)
        assert browse is not None and browse.is_current() and h.queries.is_current(found)

        go_on.set()
        await h.shares.updated()

        assert not browse.is_current()
        assert not h.queries.is_current(found)

    async def test_nothing_is_checked_for_another_directory(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        await h.open(shared('/a'))
        await h.add('/a', 'song')
        asked: list[int] = []
        read = h.index.files

        async def files(share_id: int, **kwargs):
            asked.append(share_id)
            return await read(share_id, **kwargs)

        monkeypatch.setattr(h.index, 'files', files)
        # A link could lead to it, so all of them are scanned again
        h.change(shared('/a'), shared('/b'))
        await h.shares.updated()

        assert asked == [await h.id_of('/b')]


class TestNested:
    """A directory for friends inside one for everyone"""

    OUTER = shared('/Music')
    INNER = shared('/Music/Private', access=ShareAccess.FRIENDS)

    async def test_an_aliased_child_owns_its_subtree_even_before_it_has_an_id(self, h: Harness):
        await h.open(self.OUTER, shared('/Video'))
        await h.add('/Music', 'Private\\song', 'Privately\\song')
        video = await h.id_of('/Video')
        before = await h.queries.shares_reply(STRANGER)
        assert before is not None and before.is_current()

        h.change(self.OUTER, replace(self.INNER, alias='Secret'), shared('/Video'))
        path = absolute('/Music/Private/song')
        plan = h.shares.plan
        assert path.parent not in plan.ids
        assert plan.owner(path) is None
        assert plan.places([path]) == (set(), {})
        assert not before.is_current()
        assert h.shares.view_for(STRANGER).open == {video}
        assert not h.finds('Music\\Private\\song')
        assert h.finds('Music\\Privately\\song')

        await h.settle()
        child = await h.id_of('/Music/Private')
        assert h.shares.plan.places([path]) == (set(), {child: {('song',)}})
        await h.add('/Music/Private', 'song')
        assert not h.finds('Secret\\song')
        assert h.finds('Secret\\song', FRIEND)
        assert not before.is_current()

    async def test_the_outer_one_does_not_give_its_files(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        await h.open(self.OUTER)
        await h.add('/Music', 'song', 'Private\\secret', 'Private\\x\\secret', 'Privately\\song')
        outer = await h.id_of('/Music')
        started, go_on = asyncio.Event(), asyncio.Event()
        remove_folder = h.index.remove_folder

        async def slow(share_id: int, folder: str) -> None:
            started.set()
            await go_on.wait()
            await remove_folder(share_id, folder)

        monkeypatch.setattr(h.index, 'remove_folder', slow)
        h.change(self.OUTER, self.INNER)

        # Not before the files of the inner one are taken out of it
        assert h.shares.view_for(STRANGER).open == set()
        await started.wait()
        assert h.shares.view_for(STRANGER).open == set()
        assert not h.finds('Music\\Private\\secret')
        assert h.finds('Music\\song')
        go_on.set()
        await h.settle()

        assert h.shares.view_for(STRANGER).open == {outer}
        assert (await h.index.counts())[outer].files == 2
        assert h.shares.counts().files == 2

    async def test_it_has_its_own_files_and_access(self, h: Harness):
        await h.open(self.OUTER, self.INNER)
        await h.add('/Music/Private', 'secret')

        assert h.finds('Music\\Private\\secret', FRIEND)
        assert not h.finds('Music\\Private\\secret', STRANGER)

    async def test_it_is_separated_again_when_it_comes_back(self, h: Harness):
        await h.open(self.OUTER, self.INNER)
        h.change(self.OUTER)
        await h.settle()
        await h.add('/Music', 'Private\\secret')

        h.change(self.OUTER, self.INNER)
        assert h.shares.view_for(STRANGER).open == set()
        await h.settle()

        assert (await h.index.counts()) == {}


class TestCounts:
    async def test_the_server_is_told_what_a_stranger_sees(self, h: Harness):
        hidden = shared('/b', access=ShareAccess.FRIENDS)
        await h.open(shared('/a'), hidden)
        await h.add('/a', 'x\\1', 'x\\2', 'y\\1')
        await h.add('/b', '1')

        h.component.session_started(INFO)
        assert h.link.sent == [m.SharedFoldersFiles.Request(2, 3)]

        h.change(shared('/a'), hidden, reveal_locked=True)
        assert h.link.sent[1:] == [m.SharedFoldersFiles.Request(3, 4)]

        h.apply(replace(h.config, users=UsersConfig()))
        await h.shares.refresh_counts()
        assert len(h.link.sent) == 2

    async def test_every_session_is_told(self, h: Harness):
        await h.open(shared('/a'))
        await h.add('/a', '1')
        assert h.link.sent == []

        h.component.session_started(INFO)
        h.component.session_ended()
        await h.add('/a', '2')
        h.component.session_started(INFO)

        assert h.link.sent == [m.SharedFoldersFiles.Request(1, 1), m.SharedFoldersFiles.Request(1, 2)]
