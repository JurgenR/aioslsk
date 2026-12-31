"""The shared directories through a real client and the mock server"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import shutil
import threading

from dirty_equals import IsPositiveInt
import pytest
import pytest_asyncio

from aioslsk._core.shares import layout, scanner
from aioslsk import (
    AudioAttributes,
    Client,
    Config,
    Credentials,
    DirectoryListing,
    RemoteFile,
    RemoteSharesStatus,
    RetryInfo,
    SearchKind,
    ShareAccess,
    ShareId,
    ShareStatus,
    TransferDirection,
    TransferSnapshot,
    TransferState,
)
from aioslsk.config import DownloadConfig, NetworkConfig, SharedDirectoryConfig, SharesConfig, TransferConfig
from aioslsk.errors import ClientStoppedError, PeerError, ShareError
from aioslsk.events import (
    ConfigChanged,
    RemoteSharesChanged,
    ScanFinished,
    ScanStarted,
    SearchRequestReceived,
    SearchStarted,
    SharedDirectoryAdded,
    SharedDirectoryRemoved,
    SharedDirectoryStatusChanged,
    SharedDirectoryUpdated,
    ShareEvent,
)
from aioslsk._core.shares.replies import MAX_REPLY_AGE
from aioslsk._transport.connection import MessageConnection
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk.protocol import messages as m
from tests.e2e.mock.server import MockServer
from tests.e2e.test_mock_server import free_port
from tests.waiting import eventually, let_the_loop_run

LOCALHOST = '127.0.0.1'


class Sharer:
    """A client with directories to share, and what it published"""

    def __init__(self, client: Client, root: Path, server: MockServer) -> None:
        self.client = client
        self.root = root
        self.server = server
        self.events: list[object] = []
        client.events.on(ShareEvent, self.events.append)
        client.events.on(ConfigChanged, self.events.append)

    def write(self, path: str) -> Path:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('x')
        return file

    def of(self, kind: type) -> list:
        return [event for event in self.events if isinstance(event, kind)]

    @property
    def told(self) -> tuple[int, int]:
        """What the server knows about our shares"""
        stats = self.server.find_user_by_name('alice')
        return stats.shared_folder_count, stats.shared_file_count

    async def idle(self) -> None:
        await eventually(lambda: not self.client.shares.scan_running)
        await let_the_loop_run()


@pytest_asyncio.fixture
async def make(clock: ManualClock, tmp_path: Path) -> AsyncIterator[Callable[..., Sharer]]:
    port = free_port()
    server = MockServer(hostname=LOCALHOST, ports={port})
    await server.connect(start_serving=True)
    made: list[Client] = []

    class ManualClient(Client):
        _strict = True

        def _make_clock(self) -> ManualClock:
            return clock

    def build(*directories: SharedDirectoryConfig, extractor=lambda path: None, **shares: object) -> Sharer:
        config = Config(
            Credentials('alice', 'secret'),
            NetworkConfig(server_host=LOCALHOST, server_port=port, listening_port=0, obfuscated_port=0, upnp=False),
            data_dir=tmp_path / 'data',
            shares=SharesConfig(directories, **shares),  # type: ignore[arg-type]
        )
        client = ManualClient(config, attribute_extractor=extractor)
        made.append(client)
        return Sharer(client, tmp_path, server)

    yield build
    for client in made:
        await client.stop()

    await server.disconnect()


@pytest.fixture
def music(tmp_path: Path) -> Path:
    path = tmp_path / 'Music'
    (path / 'album').mkdir(parents=True)
    (path / 'album' / 'song.mp3').write_text('x')
    (path / 'loose.mp3').write_text('xx')
    return path


class TestStarting:
    async def test_the_start_scans_and_tells_the_server(self, make, music: Path):
        read: list[Path] = []

        def extractor(path: Path) -> AudioAttributes:
            read.append(path)
            return AudioAttributes(bitrate=1)

        alice = make(SharedDirectoryConfig(music), extractor=extractor)
        await alice.client.start()
        await alice.idle()

        (directory,) = alice.client.shares.directories
        assert (directory.path, directory.alias, directory.alias_is_default) == (music, 'Music', True)
        assert (directory.status, directory.folders, directory.files, directory.size) == (ShareStatus.READY, 2, 2, 3)
        assert directory.last_scan is not None
        assert sorted(path.name for path in read) == ['loose.mp3', 'song.mp3']
        await eventually(lambda: alice.told == (2, 2))
        stats = alice.client.shares.stats()
        assert (stats.files, stats.public_files, stats.size) == (2, 2, 3)
        assert [type(event) for event in alice.events] == [
            ScanStarted,
            SharedDirectoryStatusChanged,
            *[type(event) for event in alice.events if type(event).__name__ == 'ScanProgressed'],
            SharedDirectoryStatusChanged,
            ScanFinished,
        ]

    async def test_without_shared_directories_nothing_is_scanned(self, make):
        alice = make()
        await alice.client.start()
        await alice.idle()

        assert alice.events == []

    async def test_the_start_does_not_scan_when_it_is_off(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music), scan_on_start=False)
        await alice.client.start()
        await alice.idle()
        assert len(alice.of(ScanFinished)) == 1, "it is new"

        await alice.client.stop()
        # Still there to look at, and what it says does not depend on the scan
        assert alice.client.shares.directories[0].files == 2
        await alice.client.start()
        await alice.idle()

        assert len(alice.of(ScanFinished)) == 1
        assert alice.client.shares.directories[0].status is ShareStatus.READY
        await eventually(lambda: alice.told == (2, 2))

    async def test_rules_that_changed_while_it_was_stopped(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music), scan_on_start=False)
        await alice.client.start()
        await alice.idle()
        await alice.client.stop()

        shares = SharesConfig((SharedDirectoryConfig(music, exclude=(music / 'album',)),), scan_on_start=False)
        await alice.client.update_config(replace(alice.client.config, shares=shares))
        await alice.client.start()
        await alice.idle()

        assert alice.client.shares.stats().files == 1

    async def test_an_alias_that_another_directory_got(self, make, music: Path, tmp_path: Path):
        alice = make(SharedDirectoryConfig(music))
        await alice.client.start()
        await alice.client.stop()
        shares = SharesConfig((SharedDirectoryConfig(tmp_path / 'b', alias='music'), SharedDirectoryConfig(music)))

        with pytest.raises(ShareError):
            await alice.client.update_config(replace(alice.client.config, shares=shares))

        again = make(*shares.directories)
        with pytest.raises(ShareError):
            await again.client.start()

    async def test_the_interval(self, make, music: Path, clock: ManualClock):
        alice = make(SharedDirectoryConfig(music), rescan_interval=timedelta(hours=1))
        await alice.client.start()
        await alice.idle()
        alice.write('Music/new.mp3')

        await clock.advance(3601)
        await alice.idle()
        assert alice.client.shares.stats().files == 3

        shares = replace(alice.client.config.shares, rescan_interval=None)
        await alice.client.update_config(replace(alice.client.config, shares=shares))
        await clock.advance(7200)
        await alice.idle()
        assert len(alice.of(ScanFinished)) == 2


class TestChanging:
    async def test_adding(self, make, music: Path):
        alice = make()
        await alice.client.start()

        added = await alice.client.shares.add_directory(str(music), alias='Songs')
        assert (added.alias, added.path) == ('Songs', music)
        await alice.idle()

        assert alice.client.config.shares.directories == (SharedDirectoryConfig(music, alias='Songs'),)
        assert alice.client.shares.get_directory(added.id) == alice.client.shares.get_directory(music)
        assert alice.client.shares.get_directory(added.id).files == 2
        assert [type(event) for event in alice.events[:3]] == [ConfigChanged, SharedDirectoryAdded, ScanStarted]
        await eventually(lambda: alice.told == (2, 2))

    async def test_adding_without_a_scan(self, make, music: Path):
        alice = make()
        await alice.client.start()

        added = await alice.client.shares.add_directory(music, scan=False)
        await alice.idle()
        assert (added.status, alice.of(ScanStarted)) == (ShareStatus.PENDING_SCAN, [])

        result = await alice.client.shares.scan([added.id])
        assert result.shares[0].added == 2

    async def test_what_cannot_be_added(self, make, music: Path, tmp_path: Path):
        alice = make(SharedDirectoryConfig(music, alias='Songs'))
        incomplete = tmp_path / 'downloads' / 'unfinished'
        incomplete.mkdir(parents=True)
        (tmp_path / 'other').mkdir()
        with pytest.raises(ClientStoppedError):
            await alice.client.shares.add_directory(tmp_path / 'other')

        await alice.client.start()
        download = DownloadConfig(tmp_path / 'downloads', incomplete_directory=incomplete)
        await alice.client.update_config(replace(alice.client.config, transfers=TransferConfig(download)))
        before = alice.client.config

        for path, alias, reason in (
            (tmp_path / 'missing', None, 'not a directory'),
            (music / 'loose.mp3', None, 'not a directory'),
            (music, None, 'already'),
            (incomplete, None, 'incomplete'),
            (tmp_path / 'other', 'SONGS', 'in use'),
        ):
            with pytest.raises(ShareError, match=reason):
                await alice.client.shares.add_directory(path, alias=alias)

        with pytest.raises(ValueError, match='users'):
            await alice.client.shares.add_directory(tmp_path / 'other', users='bob')

        assert alice.client.config is before

    async def test_updating(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music, alias='Songs'))
        await alice.client.start()
        await alice.idle()
        alice.events.clear()

        updated = await alice.client.shares.update_directory(music, access=ShareAccess.USERS, users=['bob'])
        await alice.idle()

        assert (updated.alias, updated.access, updated.users) == ('Songs', ShareAccess.USERS, {'bob'})
        assert alice.client.shares.stats().public_files == 0
        await eventually(lambda: alice.told == (0, 0))
        assert [type(event) for event in alice.events] == [ConfigChanged, SharedDirectoryUpdated]

        updated = await alice.client.shares.update_directory(updated.id, alias=None, exclude=[music / 'album'])
        await alice.idle()
        assert (updated.alias, updated.users) == ('Music', {'bob'})
        assert alice.client.shares.stats().files == 1

        with pytest.raises(ShareError, match='not shared'):
            await alice.client.shares.update_directory(music / 'album')

        with pytest.raises(ValueError, match='no shared directory'):
            await alice.client.shares.update_directory(ShareId(99))

    async def test_removing(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music))
        await alice.client.start()
        await alice.idle()

        await alice.client.shares.remove_directory(alice.client.shares.directories[0].id)

        assert alice.client.shares.directories == ()
        await eventually(lambda: len(alice.of(SharedDirectoryRemoved)) == 1)
        assert alice.of(SharedDirectoryRemoved)[0].snapshot.files == 2
        await eventually(lambda: alice.told == (0, 0))
        assert (music / 'loose.mp3').exists()
        with pytest.raises(ShareError, match='not shared'):
            await alice.client.shares.remove_directory(music)

    @pytest.mark.parametrize('leaves_a_folder', [False, True])
    async def test_a_directory_that_disappears(
        self, make, music: Path, leaves_a_folder: bool, monkeypatch: pytest.MonkeyPatch
    ):
        mounts = {str(music.resolve())}
        monkeypatch.setattr(os.path, 'ismount', lambda path: str(path) in mounts)
        alice = make(SharedDirectoryConfig(music))
        await alice.client.start()
        await alice.idle()
        music.rename(music.with_name('away'))
        mounts.clear()
        if leaves_a_folder:
            music.mkdir()

        await alice.client.shares.scan()

        (directory,) = alice.client.shares.directories
        assert (directory.status, directory.files) == (ShareStatus.UNAVAILABLE, 2)
        assert directory.last_error
        assert alice.told == (2, 2)

    async def test_a_directory_that_is_emptied(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music))
        await alice.client.start()
        await alice.idle()
        shutil.rmtree(music)
        music.mkdir()

        await alice.client.shares.scan()

        (directory,) = alice.client.shares.directories
        assert (directory.status, directory.files, directory.last_error) == (ShareStatus.READY, 0, None)
        assert alice.told == (0, 0)


class TestScanning:
    async def test_a_nested_share_becomes_private_during_a_scan(self, make, music: Path):
        reached, release = threading.Event(), threading.Event()

        def extractor(path: Path) -> None:
            reached.set()
            assert release.wait(10)

        alice = make(SharedDirectoryConfig(music), extractor=extractor)
        await alice.client.start()
        try:
            await eventually(reached.is_set)
            shares = alice.client._run.shares
            await shares.updated()
            reply = await shares.queries.shares_reply('bob')
            assert reply is not None and reply.is_current()
            assert shares.catalog.resolve(r'Music\album\song.mp3', 'bob') is not None

            await alice.client.shares.add_directory(music / 'album', alias='Private', access=ShareAccess.FRIENDS)
            assert not reply.is_current()
            assert shares.catalog.resolve(r'Music\album\song.mp3', 'bob') is None
            assert shares.catalog.resolve(r'Music\loose.mp3', 'bob') is not None

        finally:
            release.set()

        await alice.idle()
        assert shares.catalog.resolve(r'Private\song.mp3', 'bob') is None
        assert shares.catalog.resolve(r'Music\album\song.mp3', 'bob') is None
        assert alice.client.shares.stats().public_files == 1
        assert alice.client.shares.stats().files == 2

    async def test_an_empty_root_changes_rules_while_another_is_read(self, make, music: Path, tmp_path: Path):
        """One retry completes the original scan, with no second automatic scan."""
        reached, release = threading.Event(), threading.Event()

        def extractor(path: Path) -> None:
            reached.set()
            assert release.wait(10)

        empty = tmp_path / 'empty'
        empty.mkdir()
        alice = make(SharedDirectoryConfig(music), SharedDirectoryConfig(empty), extractor=extractor)
        await alice.client.start()
        try:
            await eventually(reached.is_set)
            shares = alice.client._run.shares
            before = shares.catalog.plan
            root = before.ids[empty]
            await alice.client.shares.update_directory(empty, exclude=[empty / 'private'])
            after = shares.catalog.plan
            assert before.targets[root] != after.targets[root]
            marker = next(row for row in await shares.catalog._index.shares() if row.id == root)
            assert marker.scanned_at is None

        finally:
            release.set()

        await alice.idle()
        marker = next(row for row in await shares.catalog._index.shares() if row.id == root)
        assert marker.scanned_with == after.targets[root].fingerprint
        assert len(alice.of(ScanStarted)) == len(alice.of(ScanFinished)) == 1
        assert alice.client.shares.get_directory(empty).status is ShareStatus.READY

    async def test_unchanged_scans_reuse_the_plan(self, make, music: Path, monkeypatch):
        alice = make(SharedDirectoryConfig(music))
        await alice.client.start()
        await alice.idle()

        def unexpected(*args):
            pytest.fail('a stable scan rebuilt its target')

        monkeypatch.setattr(layout, 'scan_target', unexpected)
        await alice.client.shares.scan()
        await alice.client.shares.refresh(music / 'album')
        await alice.client.shares.why_excluded(music / 'loose.mp3')

    async def test_cancelling(self, make, music: Path):
        reached, release = threading.Event(), threading.Event()

        def extractor(path: Path) -> None:
            reached.set()
            assert release.wait(10)

        alice = make(SharedDirectoryConfig(music), extractor=extractor)
        await alice.client.start()
        await eventually(reached.is_set)
        waiting = asyncio.ensure_future(alice.client.shares.scan())
        await let_the_loop_run()
        cancelling = asyncio.ensure_future(alice.client.shares.cancel_scan())
        await let_the_loop_run()
        release.set()
        await cancelling

        assert (await waiting).cancelled
        assert not alice.client.shares.scan_running

    async def test_stopping_during_a_scan(self, make, music: Path):
        reached, release = threading.Event(), threading.Event()

        def extractor(path: Path) -> None:
            reached.set()
            assert release.wait(10)

        alice = make(SharedDirectoryConfig(music), extractor=extractor)
        await alice.client.start()
        await eventually(reached.is_set)
        waiting = asyncio.ensure_future(alice.client.shares.scan())
        await let_the_loop_run()
        stopping = asyncio.ensure_future(alice.client.stop())
        await let_the_loop_run()
        release.set()
        await stopping

        assert (await waiting).cancelled
        with pytest.raises(ClientStoppedError):
            await alice.client.shares.scan()

    async def test_an_id_that_does_not_exist(self, make):
        alice = make()
        await alice.client.start()

        with pytest.raises(ValueError, match='no shared directory'):
            await alice.client.shares.scan([ShareId(99)])

    async def test_refreshing(self, make, music: Path, tmp_path: Path):
        inner = music / 'inner'
        inner.mkdir()
        alice = make(SharedDirectoryConfig(music), SharedDirectoryConfig(inner, access=ShareAccess.FRIENDS))
        await alice.client.start()
        await alice.idle()
        shares = alice.client.shares
        for name in ('new.mp3', 'album/new.mp3', 'inner/new.mp3', 'other.mp3'):
            alice.write(f'Music/{name}')

        result = await shares.refresh(str(music / 'new.mp3'))
        assert result.shares[0].added == 1

        await shares.refresh([music / 'album', inner / 'new.mp3', tmp_path])
        await shares.refresh(tmp_path / 'elsewhere')
        assert (await shares.get_file('Music\\inner\\new.mp3')).share_id == shares.get_directory(inner).id
        # The directory around it holds all of what is shared
        assert await shares.get_file('Music\\other.mp3') is not None

    async def test_getting_a_file(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music), extractor=lambda path: AudioAttributes(bitrate=320))
        await alice.client.start()
        await alice.idle()

        file = await alice.client.shares.get_file('Music\\album\\song.mp3')

        assert (file.local_path, file.size, file.extension) == (music / 'album' / 'song.mp3', 1, 'mp3')
        assert file.attributes == AudioAttributes(bitrate=320)
        assert abs(file.modified.timestamp() - file.local_path.stat().st_mtime) < 0.001
        for path in ('Music\\missing.mp3', 'Music\\album', 'Other\\song.mp3', ''):
            assert await alice.client.shares.get_file(path) is None

    async def test_what_others_see(self, make, music: Path):
        inner = music / 'inner'
        inner.mkdir()
        (inner / 'secret song.mp3').write_text('x')
        alice = make(
            SharedDirectoryConfig(music),
            SharedDirectoryConfig(inner, access=ShareAccess.USERS, users=frozenset({'bob'})),
            extractor=lambda path: AudioAttributes(bitrate=320),
        )
        await alice.client.start()
        await alice.idle()
        shares = alice.client.shares
        loose = RemoteFile('Music\\loose.mp3', 2, 'mp3', AudioAttributes(bitrate=320))
        song = RemoteFile('Music\\album\\song.mp3', 1, 'mp3', AudioAttributes(bitrate=320))
        secret = RemoteFile('Music\\inner\\secret song.mp3', 1, 'mp3', AudioAttributes(bitrate=320))

        assert await shares.list_directory('Music') == DirectoryListing('Music', (loose,))
        assert await shares.list_directory('Music\\album\\', as_user='eve') == DirectoryListing('Music\\album', (song,))
        for user, files in ((None, (secret,)), ('bob', (secret,)), ('eve', ())):
            assert (await shares.list_directory('Music\\inner', as_user=user)).files == files

        for path in ('', '\\', 'Mus', 'Other', 'Music\\missing', 'Music\\loose.mp3'):
            assert (await shares.list_directory(path)).files == ()

        async def found(as_user: str | None) -> tuple[set[RemoteFile], tuple[RemoteFile, ...]]:
            matches = await shares.search('song', as_user=as_user)
            return set(matches.files), matches.locked

        assert await found(None) == ({song, secret}, ())
        assert await found('bob') == ({song, secret}, ())
        assert await found('eve') == ({song}, ())
        assert len((await shares.search('song', limit=1)).files) == 1
        assert (await shares.search('')).files == ()

        config = alice.client.config
        await alice.client.update_config(replace(config, shares=replace(config.shares, reveal_locked=True)))
        assert await found('eve') == ({song}, (secret,))
        assert (await shares.list_directory('Music\\inner', as_user='eve')).files == ()

        await alice.client.users.block('eve')
        assert await found('eve') == (set(), ())
        assert (await shares.list_directory('Music', as_user='eve')).files == ()

        await alice.client.stop()
        with pytest.raises(ClientStoppedError):
            await shares.search('song')

    async def test_why_something_is_excluded(self, make, music: Path, tmp_path: Path):
        alice = make(SharedDirectoryConfig(music, exclude=(music / 'album',)))
        await alice.client.start()
        why = alice.client.shares.why_excluded

        assert await why(music / 'loose.mp3') is None
        assert await why(music) is None
        assert 'album' in await why(music / 'album' / 'song.mp3')
        assert 'Thumbs.db' in await why(music / 'x' / 'thumbs.db')
        assert 'not in a shared directory' in await why(tmp_path)

    async def test_new_rules_count_before_the_walk(self, make, music: Path, monkeypatch: pytest.MonkeyPatch):
        alice = make(SharedDirectoryConfig(music))
        shares = alice.client.shares
        await alice.client.start()
        await alice.idle()
        assert len((await shares.search('song')).files) > 0
        reached, release = threading.Event(), threading.Event()
        next_folders = scanner._next_folders

        def blocked(folders):
            reached.set()
            assert release.wait(10)
            return next_folders(folders)

        monkeypatch.setattr(scanner, '_next_folders', blocked)
        try:
            config = alice.client.config
            rules = replace(config.shares.exclude, names=('*song*',))
            await alice.client.update_config(replace(config, shares=replace(config.shares, exclude=rules)))
            await eventually(reached.is_set)
            await alice.client._run.shares.updated()

            assert (await shares.search('song')).files == ()

        finally:
            release.set()

        await alice.idle()


class TestAnswering:
    """Another client that looks at what we share"""

    async def test_searching(self, make, music: Path, tmp_path: Path):
        (music / 'album' / 'banned phrase song.mp3').write_bytes(b'x')
        alice = make(SharedDirectoryConfig(music), extractor=lambda path: AudioAttributes(bitrate=320))
        received: list[SearchRequestReceived] = []
        alice.client.events.on(SearchRequestReceived, received.append)
        await alice.client.start()
        await alice.idle()
        config = replace(alice.client.config, credentials=Credentials('bob', 'secret'), data_dir=tmp_path / 'bob')
        bob = type(alice.client)(replace(config, shares=SharesConfig()))
        await bob.start()
        try:
            async with await bob.search.start('song', user='alice') as search:
                (result,) = await search.collect(max_results=1)

            assert result.username == 'alice'
            assert [file.remote_path for file in result.files] == ['Music\\album\\song.mp3']
            assert result.files[0].attributes == AudioAttributes(bitrate=320)
            assert received == [SearchRequestReceived('bob', 'song', 1)]

            await bob.search.wishlist.add('song')
            going_on = await bob.search.start('missing')

        finally:
            await bob.stop()

        assert not going_on.active
        assert bob.search.active == ()

    async def test_a_result_does_not_change_what_the_server_said(self, make, music: Path, tmp_path: Path):
        """A reply tells the speed of the user too, v1 put it over the one of
        the server
        """
        alice = make(SharedDirectoryConfig(music))
        await alice.client.start()
        await alice.idle()
        config = replace(alice.client.config, credentials=Credentials('bob', 'secret'), data_dir=tmp_path / 'bob')
        bob = type(alice.client)(replace(config, shares=SharesConfig()))
        await bob.start()
        try:
            async with await bob.users.watch('alice'):
                await eventually(lambda: bob.users.get('alice') and bob.users.get('alice').stats)
                before = bob.users.get('alice')

                async with await bob.search.start('song', user='alice') as search:
                    await search.collect(max_results=1)

                assert bob.users.get('alice') == before

        finally:
            await bob.stop()

    async def test_the_wishlist(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music))
        await alice.client.search.wishlist.add('song')
        started: list[SearchStarted] = []
        alice.client.events.on(SearchStarted, started.append)

        await alice.client.start()
        await eventually(lambda: bool(started))

        assert (started[0].search.query, started[0].search.kind) == ('song', SearchKind.WISHLIST)
        assert [search.id for search in alice.client.search.active] == [started[0].search.id]

    async def test_browsing(self, make, music: Path, tmp_path: Path):
        alice = make(SharedDirectoryConfig(music), extractor=lambda path: AudioAttributes(bitrate=320))
        await alice.client.start()
        await alice.idle()
        config = replace(alice.client.config, credentials=Credentials('bob', 'secret'), data_dir=tmp_path / 'bob')
        bob = type(alice.client)(replace(config, shares=SharesConfig()))
        await bob.start()
        try:
            run = bob._run
            async with run.requests.expect(m.PeerDirectoryContentsReply.Request, peer='alice', key=5) as listing:
                await run.pool.send('alice', m.PeerDirectoryContentsRequest.Request(5, 'Music\\album'))
                message = await listing.wait(10)

            assert [file.filename for file in message.directories[0].files] == ['song.mp3']

            shares = await bob.users.browse('alice')
            assert [(d.directory, [f.remote_path for f in d.files]) for d in shares.directories] == [
                ('Music', ['Music\\loose.mp3']),
                ('Music\\album', ['Music\\album\\song.mp3']),
            ]

        finally:
            await bob.stop()


class TestFilesOfTheLibrary:
    """Our own files are never shared, wherever the application puts them"""

    @staticmethod
    async def names(alice: Sharer) -> set[str]:
        # Everything that has a word of these in its path
        found = [await alice.client.shares.search(word) for word in ('data', 'aioslsk', 'lock', 'loose', 'song')]
        return {file.remote_path for matches in found for file in matches.files}

    async def test_the_data_directory_inside_a_share(self, make, music: Path, tmp_path: Path):
        alice = make(SharedDirectoryConfig(tmp_path, alias='all'))
        await alice.client.start()
        await alice.idle()

        assert (tmp_path / 'data' / 'aioslsk.db').exists()
        assert await self.names(alice) == {'all\\Music\\loose.mp3', 'all\\Music\\album\\song.mp3'}
        assert await alice.client.shares.why_excluded(tmp_path / 'data' / 'aioslsk.db') is not None

    @pytest.mark.parametrize('inside', ['', 'Music'])
    async def test_a_share_in_the_data_directory(self, make, tmp_path: Path, inside: str):
        data = tmp_path / 'data'
        song = data / 'Music' / 'song.mp3'
        song.parent.mkdir(parents=True)
        song.write_text('x')
        alice = make(SharedDirectoryConfig(data / inside, alias='all'))
        await alice.client.start()
        await alice.idle()

        assert await self.names(alice) == {'all\\song.mp3' if inside else 'all\\Music\\song.mp3'}

    async def test_a_link_to_the_data_directory(self, make, tmp_path: Path):
        data = tmp_path / 'data'
        data.mkdir()
        (data / 'song.mp3').write_text('x')
        try:
            (tmp_path / 'library').symlink_to(data, target_is_directory=True)

        except OSError:
            pytest.skip("this user cannot make links")

        alice = make(SharedDirectoryConfig(tmp_path / 'library', alias='all'))
        await alice.client.start()
        await alice.idle()

        assert await self.names(alice) == {'all\\song.mp3'}
        assert await alice.client.shares.why_excluded(tmp_path / 'library' / 'aioslsk.db') is not None

    async def test_a_partial_download_in_the_directory_of_before(self, make, music: Path):
        alice = make(SharedDirectoryConfig(music, alias='all'))
        await alice.client.start()
        install_id = alice.client._run.database.install_id
        alice.write(f'Music/pending/{install_id}-7-song.mp3')
        alice.write('Music/pending/zzzzzz-7-song.mp3')
        await alice.client.shares.scan()

        assert await self.names(alice) == {
            'all\\loose.mp3',
            'all\\album\\song.mp3',
            # Of nobody we know, the user can have given this name
            'all\\pending\\zzzzzz-7-song.mp3',
        }


async def test_a_disk_that_is_gone_after_a_restart(make, music: Path, monkeypatch: pytest.MonkeyPatch):
    mounts = {str(music.resolve()), str(music.parent.resolve())}
    monkeypatch.setattr(os.path, 'ismount', lambda path: str(path) in mounts)
    alice = make(SharedDirectoryConfig(music))
    await alice.client.start()
    await alice.idle()
    await alice.client.stop()
    mounts.discard(str(music.resolve()))
    (music / 'loose.mp3').unlink()

    again = make(SharedDirectoryConfig(music))
    await again.client.start()
    await again.client.shares.scan()

    (share,) = again.client.shares.directories
    assert (share.status, share.files) == (ShareStatus.UNAVAILABLE, 2)


@pytest.mark.parametrize('at_once', [True, False])
async def test_files_that_were_moved_off_a_disk(make, music: Path, at_once: bool, monkeypatch: pytest.MonkeyPatch):
    """The directory is added again to say that it is not on the disk any more"""
    mounts = {str(music.resolve()), str(music.parent.resolve())}
    monkeypatch.setattr(os.path, 'ismount', lambda path: str(path) in mounts)
    alice = make(SharedDirectoryConfig(music))
    client = alice.client
    await client.start()
    await alice.idle()
    mounts.discard(str(music.resolve()))
    (music / 'loose.mp3').unlink()
    await client.shares.scan()
    (share,) = client.shares.directories
    assert (share.status, share.files) == (ShareStatus.UNAVAILABLE, 2)

    shares = client.config.shares
    await client.update_config(replace(client.config, shares=replace(shares, directories=())))
    if not at_once:
        await alice.idle()

    await client.update_config(replace(client.config, shares=shares))
    # Nobody has to ask for a scan
    await eventually(lambda: [share.status for share in client.shares.directories] == [ShareStatus.READY])

    (share,) = client.shares.directories
    assert (share.status, share.files, share.last_error) == (ShareStatus.READY, 1, None)


async def test_looking_at_the_shares_of_another_client(make, music: Path, tmp_path: Path):
    (tmp_path / 'secret').mkdir()
    (tmp_path / 'secret' / 'hidden').write_text('x')
    alice = make(
        SharedDirectoryConfig(music),
        SharedDirectoryConfig(tmp_path / 'secret', access=ShareAccess.FRIENDS),
        extractor=lambda path: AudioAttributes(bitrate=320),
        reveal_locked=True,
    )
    await alice.client.start()
    await alice.idle()
    config = replace(alice.client.config, credentials=Credentials('bob', 'secret'), data_dir=tmp_path / 'bob')
    bob = type(alice.client)(replace(config, shares=SharesConfig()))
    await bob.start()
    try:
        listing = await bob.users.browse('alice')

        # The same as alice sees for bob
        for directory in listing.directories:
            assert directory == await alice.client.shares.list_directory(directory.directory, as_user='bob')
            assert directory == await bob.users.get_directory('alice', directory.directory)

        assert [directory.directory for directory in listing.directories] == ['Music', 'Music\\album']
        assert listing.directories[1].files == (
            RemoteFile('Music\\album\\song.mp3', 1, 'mp3', AudioAttributes(bitrate=320)),
        )
        assert [file.remote_path for directory in listing.locked for file in directory.files] == ['secret\\hidden']
        assert (await bob.users.get_directory('alice', 'secret')).files == ()

        with pytest.raises(ValueError, match='timeout'):
            await bob.users.browse('alice', timeout=0)

        await alice.client.users.add_friend('bob')
        assert (await bob.users.browse('alice')).locked == ()

    finally:
        await bob.stop()


async def test_downloading_a_directory_of_another_client(make, music: Path, tmp_path: Path):
    """From the question to the files on disk, over real connections"""
    (music / 'album' / 'CD1').mkdir()
    (music / 'album' / 'CD1' / 'first.mp3').write_text('first')
    alice = make(SharedDirectoryConfig(music))
    await alice.client.start()
    await alice.idle()
    config = replace(
        alice.client.config,
        credentials=Credentials('bob', 'secret'),
        data_dir=tmp_path / 'bob',
        shares=SharesConfig(),
        transfers=TransferConfig(download=DownloadConfig(directory=tmp_path / 'downloads', min_free_space=0)),
    )
    bob = type(alice.client)(config)
    await bob.start()
    try:
        transfers = await bob.transfers.download_directory('alice', 'Music\\album')
        async with asyncio.timeout(20):
            snapshots = [await transfer.wait() for transfer in transfers]

        album = tmp_path / 'downloads' / 'album'
        song, first = snapshots
        # The clock of the clients stands still
        assert song == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path='Music\\album\\song.mp3',
            state=TransferState.COMPLETE,
            size=len('x'),
            bytes_transferred=len('x'),
            speed=0.0,
            destination=album / 'song.mp3',
            incomplete_path=None,
            local_path=album / 'song.mp3',
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
            started_at=datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
            finished_at=datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
            connecting_step=None,
        )
        assert first == TransferSnapshot(
            id=IsPositiveInt,
            direction=TransferDirection.DOWNLOAD,
            username='alice',
            remote_path='Music\\album\\CD1\\first.mp3',
            state=TransferState.COMPLETE,
            size=len('first'),
            bytes_transferred=len('first'),
            speed=0.0,
            destination=album / 'CD1' / 'first.mp3',
            incomplete_path=None,
            local_path=album / 'CD1' / 'first.mp3',
            queue=None,
            retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
            failure=None,
            created_at=datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
            started_at=datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
            finished_at=datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
            connecting_step=None,
        )
        assert (tmp_path / 'downloads' / 'album' / 'song.mp3').read_text() == 'x'
        assert (tmp_path / 'downloads' / 'album' / 'CD1' / 'first.mp3').read_text() == 'first'

        # The same downloads, and only the directory itself
        assert await bob.transfers.download_directory('alice', 'Music\\album', recursive=False) == transfers[:1]
        assert await bob.transfers.download_directory('alice', 'Music\\nothing') == []

        # From a list that is there, after the user left
        async with await bob.users.open_shares('alice') as shares:
            async with asyncio.timeout(20):
                assert await shares.wait() is RemoteSharesStatus.COMPLETE

            await alice.client.stop()
            assert await bob.transfers.download_directory('alice', 'Music\\album', shares=shares) == transfers
            for remote_path, recursive in (('Music\\album', False), ('Music\\album\\CD1', True)):
                [found] = await bob.transfers.download_directory(
                    'alice', remote_path, shares=shares, recursive=recursive
                )
                assert found in transfers

    finally:
        await bob.stop()


async def test_a_user_that_stops_while_we_look_at_its_shares(make, music: Path, tmp_path: Path, monkeypatch):
    """The error comes at once, and the next question gets its own answer"""
    alice = make(SharedDirectoryConfig(music), extractor=lambda path: None)
    await alice.client.start()
    await alice.idle()
    config = replace(alice.client.config, credentials=Credentials('bob', 'secret'), data_dir=tmp_path / 'bob')
    bob = type(alice.client)(replace(config, shares=SharesConfig()))
    await bob.start()
    try:
        whole = MessageConnection.send_serialized

        async def half(connection: MessageConnection, data: bytes, **options: object) -> bool:
            connection._writer.write(data[: len(data) // 2])
            await connection._writer.drain()
            await connection.close()
            raise ConnectionLost(CloseReason.REQUESTED)

        monkeypatch.setattr(MessageConnection, 'send_serialized', half)
        with pytest.raises(PeerError):
            async with asyncio.timeout(10):
                await bob.users.browse('alice')

        monkeypatch.setattr(MessageConnection, 'send_serialized', whole)
        listing = await bob.users.browse('alice')
        assert [directory.directory for directory in listing.directories] == ['Music', 'Music\\album']

    finally:
        await bob.stop()


async def test_shares_that_are_kept_on_disk(make, music: Path, tmp_path: Path):
    alice = make(SharedDirectoryConfig(music), extractor=lambda path: None)
    await alice.client.start()
    await alice.idle()
    config = replace(alice.client.config, credentials=Credentials('bob', 'secret'), data_dir=tmp_path / 'bob')
    bob = type(alice.client)(replace(config, shares=SharesConfig()))
    events: list[RemoteSharesChanged] = []
    bob.events.on(RemoteSharesChanged, events.append)
    left = tmp_path / 'bob' / 'remote-shares'
    left.mkdir(parents=True)
    (left / '1.db').write_text('of a crash')
    await bob.start()
    try:
        assert not left.exists()
        listing = await bob.users.browse('alice')
        async with await bob.users.open_shares('alice') as shares:
            assert await shares.wait() is RemoteSharesStatus.COMPLETE
            assert (shares.error, shares.progress) == (None, 1)
            assert [found.path for found in await shares.directories()] == ['Music']
            assert [found.path for found in await shares.directories('Music')] == ['Music\\album']
            for directory in listing.directories:
                assert await shares.files(directory.directory) == directory.files

            assert len(list(left.iterdir())) == 1

        assert list(left.iterdir()) == []
        await let_the_loop_run()
        assert [event.status for event in events] == [RemoteSharesStatus.RECEIVING, RemoteSharesStatus.COMPLETE]

        nobody = await bob.users.open_shares('nobody')
        assert await nobody.wait() is RemoteSharesStatus.FAILED
        assert isinstance(nobody.error, PeerError)
        shares = await bob.users.open_shares('alice')
        await shares.wait()

    finally:
        await bob.stop()

    assert not left.exists()
    with pytest.raises(ClientStoppedError):
        await shares.directories()
    with pytest.raises(ClientStoppedError):
        await bob.users.open_shares('alice')
    await shares.close()


async def test_lists_that_do_not_close_in_time_keep_the_data_directory(
    make, music: Path, clock: ManualClock, monkeypatch
):
    """Another client that uses it would have its lists deleted"""
    alice = make(SharedDirectoryConfig(music), extractor=lambda path: None)
    await alice.client.start()
    run = alice.client._run
    stop, release = run.user_service.remote_lists.stop, asyncio.Event()

    async def slow() -> None:
        await release.wait()
        await stop()

    monkeypatch.setattr(run.user_service.remote_lists, 'stop', slow)
    stopping = asyncio.ensure_future(alice.client.stop())
    for _ in range(60):
        await let_the_loop_run()
        if stopping.done():
            break

        await clock.advance(1)

    await stopping
    assert run.database._lock is not None
    with pytest.raises(ClientStoppedError, match='the lists of shares'):
        await alice.client.start()

    release.set()
    await eventually(lambda: run.database._lock is None)


async def test_a_client_that_stops_while_it_looks_at_shares(make, music: Path, tmp_path: Path, monkeypatch):
    alice = make(SharedDirectoryConfig(music), extractor=lambda path: None)
    await alice.client.start()
    config = replace(alice.client.config, credentials=Credentials('bob', 'secret'), data_dir=tmp_path / 'bob')
    bob = type(alice.client)(replace(config, shares=SharesConfig()))
    await bob.start()
    asked = asyncio.Event()

    async def nothing(*args: object, **options: object) -> bool:
        asked.set()
        await asyncio.Event().wait()
        return False

    monkeypatch.setattr(MessageConnection, 'send_serialized', nothing)
    browsing = asyncio.ensure_future(bob.users.browse('alice'))
    await asyncio.wait_for(asked.wait(), 10)

    await bob.stop()

    with pytest.raises(ClientStoppedError):
        await browsing


async def test_how_soon_others_see_a_change_when_they_browse(make, music: Path, clock: ManualClock):
    alice = make(SharedDirectoryConfig(music), extractor=lambda path: AudioAttributes(bitrate=320))
    await alice.client.start()
    await alice.idle()
    shares = alice.client._run.shares

    async def browse() -> list[str]:
        reply = await shares.queries.shares_reply('bob')
        assert reply is not None
        message = m.PeerSharesReply.Request.deserialize(0, reply.data)
        return sorted(file.filename for directory in message.directories for file in directory.files)

    async def finished(name: str) -> None:
        shares.file_added(alice.write(f'Music/{name}'))
        await alice.idle()

    assert await browse() == ['loose.mp3', 'song.mp3']

    # A download that is finished
    await finished('new.mp3')
    assert alice.client.shares.stats().files == 3
    assert await browse() == ['loose.mp3', 'song.mp3']
    await clock.advance(MAX_REPLY_AGE)
    assert await browse() == ['loose.mp3', 'new.mp3', 'song.mp3']

    # What a scan finds, and what is gone
    await finished('later.mp3')
    alice.write('Music/found.mp3')
    (music / 'loose.mp3').unlink()
    await alice.client.shares.scan()
    assert await browse() == ['found.mp3', 'later.mp3', 'new.mp3', 'song.mp3']


async def test_a_scan_that_does_not_end_keeps_the_database_open(make, clock: ManualClock, tmp_path: Path):
    alice = make(SharedDirectoryConfig(tmp_path / 'music'))
    (tmp_path / 'music').mkdir()
    await alice.client.start()
    await alice.idle()
    run = alice.client._run
    index = run.shares.scanner._index
    store, reached, release = index.store_files, asyncio.Event(), asyncio.Event()

    async def held(*args):
        reached.set()
        await release.wait()
        return await store(*args)

    index.store_files = held
    alice.write('music/a')
    scan = asyncio.ensure_future(alice.client.shares.scan())
    await reached.wait()
    stopping = asyncio.ensure_future(alice.client.stop())
    while not stopping.done():
        await let_the_loop_run()
        await clock.advance(5)

    await stopping
    assert run.database.is_open

    # What the scan still stores is stored
    release.set()
    result = await scan
    assert (result.cancelled, result.shares[0].added) == (True, 1)
    # The tasks that close it end a little after it is closed
    closing = ('client/stop/', 'database/')
    await eventually(lambda: not any(task.get_name().startswith(closing) for task in asyncio.all_tasks()))
    assert not run.database.is_open
