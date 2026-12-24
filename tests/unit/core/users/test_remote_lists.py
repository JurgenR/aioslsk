"""Lists of shares that are kept on disk"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import suppress
import gc
import logging
import os
from pathlib import Path
import threading
import zlib

import pytest

from aioslsk._api.remote_shares import RemoteShares
from aioslsk._core.users import remote_lists
from aioslsk._core.users.remote_lists import RemoteList
from aioslsk._model.enums import RemoteSharesStatus as Status
from aioslsk._model.errors import AioSlskError, ClientStoppedError, PeerError, RequestTimeoutError, StoreError
from aioslsk._model.events import RemoteSharesChanged
from aioslsk._model.shares import DirectoryListing
from aioslsk._store import remote_shares
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol import share_list
from aioslsk.protocol.errors import LimitExceededError, ProtocolError
from aioslsk.protocol.primitives import DirectoryData, FileData
from tests.unit.core.users.test_service import PoolConnection, Service
from tests.waiting import eventually, let_the_loop_run

Opener = Callable[..., Awaitable[RemoteShares]]


def reply(*directories: DirectoryData, locked: list[DirectoryData] | None = None) -> bytes:
    return m.PeerSharesReply.Request(list(directories), locked_directories=locked).serialize()[8:]


def directory(path: str, count: int = 1) -> DirectoryData:
    return DirectoryData(path, [FileData(1, f'{index}.mp3', index, '', []) for index in range(count)])


@pytest.fixture
async def s(scope: TaskScope, clock: ManualClock, tmp_path: Path) -> AsyncIterator[Service]:
    service = Service(scope, clock)
    await service.files.start(tmp_path)
    await let_the_loop_run()
    service.h.link.sent.clear()
    yield service
    await service.service.remote_lists.stop()
    assert os.listdir(tmp_path) == []


@pytest.fixture
def open_shares(s: Service) -> Opener:
    async def open_shares(username: str = 'alice', first: float = 300, whole: float | None = None) -> RemoteShares:
        shares = RemoteShares(await s.service.open_shares(username, first, whole))
        await let_the_loop_run()
        return shares

    return open_shares


def events(s: Service) -> list[tuple[Status, int]]:
    return [(event.status, event.directory_count) for event in s.h.events if isinstance(event, RemoteSharesChanged)]


class TestReceiving:
    async def test_it_can_be_used_while_it_comes_in(self, s: Service, open_shares: Opener, monkeypatch):
        monkeypatch.setattr(share_list, 'STEP', 50)
        shares = await open_shares()
        assert (shares.status, shares.progress, shares.error) == (Status.CONNECTING, None, None)
        assert await shares.directories() == ()

        payload = reply(*(directory(f'{index:03}\\x', index) for index in range(100)))
        sink = s.begin(s.pool.connected[0], len(payload))
        assert (shares.status, shares.progress) == (Status.RECEIVING, 0)
        half = len(payload) // 2
        await sink.write(payload[:half])
        assert shares.progress == half / len(payload)
        assert 0 < shares.directory_count < 100
        first = await shares.directories(limit=2)
        assert [(found.path, found.name, found.sent) for found in first] == [
            ('000', '000', False),
            ('001', '001', False),
        ]
        assert [file.remote_path for file in await shares.files('002\\x')] == ['002\\x\\0.mp3', '002\\x\\1.mp3']

        waiting = asyncio.ensure_future(shares.wait())
        await let_the_loop_run()
        waiting.cancel()
        await asyncio.wait([waiting])
        await sink.write(payload[half:])
        sink.finish()

        assert await shares.wait() is Status.COMPLETE
        assert (shares.progress, shares.directory_count, shares.file_count) == (1, 100, 4950)
        [found] = await shares.directories('003')
        assert (found.path, found.files, found.locked_files, found.sent) == ('003\\x', 3, 0, True)
        assert not s.pool.connected[0].aborted
        await shares.close()

    async def test_an_empty_list_is_complete(self, s: Service, open_shares: Opener):
        async with await open_shares() as shares:
            await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([]))
            assert await shares.wait() is Status.COMPLETE
            assert await shares.directories() == ()

    @pytest.mark.parametrize('end', ['lost', 'incomplete', 'damaged'])
    @pytest.mark.parametrize('before', [0, 1])
    async def test_a_list_that_is_not_complete(
        self, s: Service, open_shares: Opener, monkeypatch, end: str, before: int
    ):
        monkeypatch.setattr(share_list, 'STEP', 50)
        whole = reply(directory('a', 3), *(directory(f'{index}', 50) for index in range(20)))
        shares = await open_shares()
        sink = s.begin(s.pool.connected[0], len(whole))
        if before:
            await sink.write(whole[:-20])

        if end == 'damaged':
            # It can look like a name without an end, that closes the connection
            with suppress(LimitExceededError):
                await sink.write(b'\xff' * 100)

        elif end == 'lost':
            sink.fail(ConnectionLost(CloseReason.EOF))

        else:
            sink.finish()

        assert await shares.wait() is (Status.PARTIALLY_COMPLETE if before else Status.FAILED)
        assert type(shares.error) is PeerError
        assert len(await shares.files('a')) == (3 if before else 0)
        await let_the_loop_run()
        assert s.pool.connected[0].aborted
        await shares.close()

    async def test_nobody_there(self, s: Service, open_shares: Opener):
        s.pool.fail = True
        async with await open_shares() as shares:
            assert await shares.wait() is Status.FAILED
            assert type(shares.error) is PeerError
            assert events(s) == [(Status.FAILED, 0)]

    async def test_the_disk_is_full(self, s: Service, open_shares: Opener, monkeypatch):
        monkeypatch.setattr(remote_shares, 'MIN_FREE_SPACE', 2**62)
        async with await open_shares() as shares:
            await s.begin(s.pool.connected[0]).write(reply(directory('a')))

            # What was written counts, the limit is checked after it
            assert await shares.wait() is Status.PARTIALLY_COMPLETE
            assert type(shares.error) is StoreError
            assert (shares.directory_count, shares.file_count) == (1, 1)
            assert len(await shares.files('a')) == 1

    async def test_the_database_fails(self, s: Service, open_shares: Opener, monkeypatch):
        """What was not written does not count"""
        monkeypatch.setattr(share_list, 'STEP', 50)
        payload = reply(*(directory(f'{index}', 50) for index in range(100)))
        async with await open_shares() as shares:
            opened = shares._opened
            assert isinstance(opened, RemoteList)
            connection = opened._file._connection
            assert connection is not None
            pages = connection.execute("PRAGMA page_count").fetchone()[0]
            connection.execute(f"PRAGMA max_page_count = {pages + 10}")
            await s.begin(s.pool.connected[0]).write(payload)

            assert await shares.wait() is Status.PARTIALLY_COMPLETE
            assert type(shares.error) is StoreError
            sent = [found for found in await shares.directories() if found.sent]
            assert 0 < shares.directory_count == len(sent) < 100

    async def test_directories_before_damage_are_kept(self, s: Service, open_shares: Opener):
        """In the same piece"""
        number = 2**31
        payload = (2).to_bytes(4, 'little') + directory('a', 3).serialize() + number.to_bytes(4, 'little')
        async with await open_shares() as shares:
            with suppress(LimitExceededError):
                await s.begin(s.pool.connected[0]).write(zlib.compress(payload))

            assert await shares.wait() is Status.PARTIALLY_COMPLETE
            assert (shares.directory_count, len(await shares.files('a'))) == (1, 3)

    async def test_events_inside_a_piece(self, s: Service, open_shares: Opener, monkeypatch):
        """A small piece can unpack to a lot and take a while"""
        monkeypatch.setattr(share_list, 'STEP', 50)
        monkeypatch.setattr(remote_lists, 'EVENT_INTERVAL', 0)
        payload = reply(*(directory(f'{index}') for index in range(100)))
        async with await open_shares() as shares:
            sink = s.begin(s.pool.connected[0], len(payload))
            await sink.write(payload)
            told = [count for status, count in events(s) if status is Status.RECEIVING]
            assert len(set(told)) > 5
            assert told == sorted(told)
            sink.finish()
            await shares.wait()

    async def test_what_receiving_needs_is_given_up(self, s: Service, open_shares: Opener):
        async with await open_shares() as shares:
            await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([directory('a\\b')]))
            await shares.wait()
            opened = shares._opened
            assert isinstance(opened, RemoteList)
            assert opened._reader is None
            assert not opened._file._known

    async def test_events_are_at_most_one_a_second(
        self, s: Service, open_shares: Opener, clock: ManualClock, monkeypatch
    ):
        monkeypatch.setattr(share_list, 'STEP', 50)
        payload = reply(*(directory(f'{index}') for index in range(200)))
        async with await open_shares() as shares:
            sink = s.begin(s.pool.connected[0], len(payload))
            size = len(payload) // 10 + 1
            for start in range(0, len(payload), size):
                await clock.advance(0.3)
                await sink.write(payload[start : start + size])

            sink.finish()
            await shares.wait()

        told = events(s)
        assert [status for status, _ in told] == [Status.RECEIVING] * 3 + [Status.COMPLETE]
        assert [count for _, count in told] == sorted(count for _, count in told)
        assert told[-1] == (Status.COMPLETE, 200)


class TestTime:
    async def test_no_answer(self, open_shares: Opener, clock: ManualClock):
        async with await open_shares(first=10) as shares:
            await clock.advance(10)
            assert await shares.wait() is Status.FAILED
            assert type(shares.error) is RequestTimeoutError

    @pytest.mark.parametrize('whole', [None, 500])
    async def test_a_list_that_began_has_more_time(
        self, s: Service, open_shares: Opener, clock: ManualClock, whole: float | None
    ):
        async with await open_shares(first=10, whole=whole) as shares:
            await s.begin(s.pool.connected[0]).write(reply(directory('a'))[:-1])
            await clock.advance(499)
            assert shares.status is Status.RECEIVING
            await clock.advance(1)
            assert shares.status is (Status.RECEIVING if whole is None else Status.PARTIALLY_COMPLETE)


class TestTurns:
    async def test_a_number_of_lists_at_once(self, s: Service, open_shares: Opener, clock: ManualClock):
        """The time of the one that waits does not run"""
        opened = [await open_shares(f'user{index}', 1000) for index in range(remote_lists.MAX_INCOMING)]
        last = await open_shares('last', 10)
        await clock.advance(100)
        assert last.status is Status.CONNECTING
        assert 'last' not in {username for username, _ in s.pool.sent}

        await opened[0].close()
        await let_the_loop_run()
        assert s.pool.sent[-1][0] == 'last'
        await s.shares_from(s.pool.connected[-1], m.PeerSharesReply.Request([]))
        assert await last.wait() is Status.COMPLETE

    async def test_browsing_the_same_user(self, s: Service, open_shares: Opener, scope: TaskScope):
        shares = await open_shares()
        browsing = scope.spawn(s.service.browse('alice', 10), name='browse')
        await let_the_loop_run()
        assert len(s.pool.sent) == 1

        await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([directory('a')]))
        await shares.wait()
        await let_the_loop_run()
        await s.shares_from(s.pool.connected[1], m.PeerSharesReply.Request([directory('b')]))
        assert [found.directory for found in (await browsing).directories] == ['b']
        await shares.close()


class TestOpening:
    async def test_too_many(self, s: Service, open_shares: Opener, monkeypatch):
        monkeypatch.setattr(remote_lists, 'MAX_OPEN', 2)
        done = await open_shares('a')
        await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([]))
        await done.wait()
        waiting = await open_shares('b')
        with pytest.raises(StoreError, match='2 lists'):
            await open_shares('c')

        await done.close()
        for shares in (waiting, await open_shares('c')):
            await shares.close()

    @pytest.fixture
    def slow(self, monkeypatch) -> Iterator[tuple[threading.Event, threading.Event]]:
        """Making the database takes until the second is set"""
        making, go_on = threading.Event(), threading.Event()
        make = remote_shares.RemoteShareFile._open

        def slow(self) -> int:
            making.set()
            assert go_on.wait(10)
            return make(self)

        monkeypatch.setattr(remote_shares.RemoteShareFile, '_open', slow)
        yield making, go_on
        go_on.set()

    async def test_the_client_stops_during_it(self, s: Service, scope: TaskScope, tmp_path: Path, slow):
        making, go_on = slow
        opening = asyncio.ensure_future(s.service.open_shares('alice', 300, None))
        await eventually(making.is_set)
        stopping = scope.spawn(s.service.remote_lists.stop(), name='stop')
        await let_the_loop_run()
        assert not stopping.done()

        go_on.set()
        await stopping

        # Nothing is left that can delete what a next client makes
        assert os.listdir(tmp_path) == []
        with pytest.raises(ClientStoppedError):
            await opening
        assert s.pool.sent == []

    async def test_who_opens_is_cancelled(self, s: Service, tmp_path: Path, slow):
        making, go_on = slow
        opening = asyncio.ensure_future(s.service.open_shares('alice', 300, None))
        await eventually(making.is_set)
        opening.cancel()
        go_on.set()
        await asyncio.wait([opening])

        assert opening.cancelled()
        assert os.listdir(tmp_path / remote_shares.DIRECTORY_NAME) == []
        assert not s.files._sizes

    async def test_nothing_is_made_after_the_client_stopped(self, s: Service, tmp_path: Path):
        await s.service.remote_lists.stop()

        with pytest.raises(ClientStoppedError):
            await s.service.open_shares('alice', 300, None)

        assert os.listdir(tmp_path) == []


class TestLooking:
    @pytest.fixture
    async def shares(self, s: Service, open_shares: Opener, monkeypatch) -> AsyncIterator[RemoteShares]:
        async with await open_shares() as shares:
            opened = shares._opened
            assert isinstance(opened, RemoteList)
            opened._reader = share_list.ShareListReader(part_size=300)
            payload = reply(
                directory('m\\big', 100), directory('m\\x'), directory('n\\'), locked=[directory('m\\x', 2)]
            )
            sink = s.begin(s.pool.connected[0], len(payload))
            await sink.write(payload)
            sink.finish()
            await shares.wait()
            yield shares

    @pytest.mark.parametrize('offset', [0, 1, 9, 10, 11, 55, 99, 100, 200])
    @pytest.mark.parametrize('limit', [None, 0, 1, 10, 33, 1000])
    async def test_files_in_pages(self, shares: RemoteShares, offset: int, limit: int | None):
        everything = await shares.files('m\\big')
        assert [file.size for file in everything] == list(range(100))
        expected = everything[offset:] if limit is None else everything[offset : offset + limit]
        assert await shares.files('m\\big', offset=offset, limit=limit) == expected

    async def test_locked_files(self, shares: RemoteShares):
        assert len(await shares.files('m\\x')) == 1
        assert len(await shares.files('m\\x', locked=True)) == 2

    async def test_directories_after_another(self, shares: RemoteShares):
        [first] = await shares.directories('m', limit=1)
        assert first.path == 'm\\big'
        assert [found.path for found in await shares.directories('m', after=first.path)] == ['m\\x']
        assert [found.path for found in await shares.directories(after='m')] == ['n']
        assert [file.remote_path for file in await shares.files('n')] == ['n\\0.mp3']

    async def test_what_cannot_be_asked(self, shares: RemoteShares):
        with pytest.raises(ValueError):
            await shares.directories('m', after='n\\x')
        with pytest.raises(ValueError):
            await shares.directories(limit=-1)
        with pytest.raises(ValueError):
            await shares.files('m', offset=-1)

    async def test_a_name_that_is_damaged(self, shares: RemoteShares, monkeypatch):
        def files(part: share_list.DirectoryPart) -> None:
            raise share_list.MalformedMessageError("no")

        monkeypatch.setattr(share_list.DirectoryPart, 'files', files)
        with pytest.raises(PeerError):
            await shares.files('m\\x')


class TestClosing:
    async def test_everything_raises_after_it(self, s: Service, open_shares: Opener, tmp_path: Path):
        shares = await open_shares()
        waiting = asyncio.ensure_future(shares.wait())
        await let_the_loop_run()

        await asyncio.gather(shares.close(), shares.close())
        await shares.close()

        for asked in (waiting, shares.wait(), shares.directories(), shares.files('a')):
            with pytest.raises(AioSlskError, match='closed'):
                await asked

        assert s.pool.connected[0].aborted
        assert events(s) == []
        assert list((tmp_path / remote_shares.DIRECTORY_NAME).iterdir()) == []

    @pytest.mark.parametrize('stop', [False, True])
    async def test_while_a_batch_is_written(
        self, s: Service, open_shares: Opener, scope: TaskScope, monkeypatch, tmp_path: Path, stop: bool
    ):
        """The database is closed when nobody uses it any more"""
        writing, go_on = threading.Event(), threading.Event()
        add_part = remote_shares.RemoteShareFile._add_part

        def slow(self, connection, part) -> None:
            writing.set()
            assert go_on.wait(10)
            add_part(self, connection, part)

        monkeypatch.setattr(remote_shares.RemoteShareFile, '_add_part', slow)
        shares = await open_shares()
        sink = s.begin(s.pool.connected[0])
        reader = scope.spawn(sink.write(reply(directory('a'))), name='reader')
        await eventually(writing.is_set)

        closing = scope.spawn(s.service.remote_lists.stop() if stop else shares.close(), name='close')
        await let_the_loop_run()
        try:
            assert not closing.done()
            assert list((tmp_path / remote_shares.DIRECTORY_NAME).iterdir())

        finally:
            go_on.set()

        await closing
        await reader
        with pytest.raises(ClientStoppedError if stop else AioSlskError):
            await shares.wait()

    async def test_the_client_stops(self, s: Service, open_shares: Opener):
        shares = await open_shares()
        waiting = asyncio.ensure_future(shares.wait())
        await let_the_loop_run()

        await s.service.remote_lists.stop()

        with pytest.raises(ClientStoppedError):
            await waiting
        with pytest.raises(ClientStoppedError):
            await open_shares()

    async def test_a_handle_that_is_dropped(self, s: Service, open_shares: Opener, caplog):
        shares = await open_shares()
        with caplog.at_level(logging.WARNING):
            del shares
            gc.collect()

        assert 'without close()' in caplog.text

    async def test_a_handle_that_is_dropped_after_the_client_stopped(self, s: Service, open_shares: Opener, caplog):
        shares = await open_shares()
        await s.service.remote_lists.stop()
        with caplog.at_level(logging.WARNING):
            del shares
            gc.collect()

        assert 'without close()' not in caplog.text


async def test_connections_of_the_user_are_closed_with_it(s: Service, open_shares: Opener):
    other = PoolConnection(s.pool, 'alice')
    shares = await open_shares()
    await shares.close()
    assert other.aborted


class TestReadingADirectory:
    """What a download of a directory asks"""

    async def read(self, shares: RemoteShares, path: str, *, recursive: bool = True) -> list[list[str]]:
        found: list[list[str]] = []

        def add(listings: Sequence[DirectoryListing]) -> None:
            assert threading.current_thread() is not threading.main_thread()
            found.append([file.remote_path for listing in listings for file in listing.files])

        await shares._opened.read_directory(path, recursive, add)
        return found

    async def test_some_at_a_time(self, s: Service, open_shares: Opener, monkeypatch):
        monkeypatch.setattr(remote_lists, 'READ_FILES', 3)
        monkeypatch.setattr(remote_lists, 'READ_PARTS', 2)
        sizes = {'a\\5': 5, 'a': 1, 'b': 1, 'a\\0': 0, 'a\\1': 1, 'a\\2': 2}
        async with await open_shares() as shares:
            sent = [directory(path, count) for path, count in sizes.items()]
            await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request(sent, locked_directories=sent[:1]))

            found = await self.read(shares, 'a')

            assert [len(batch) for batch in found] == [5, 1, 3]
            assert [path for batch in found for path in batch] == [
                f'{path}\\{index}.mp3' for path, count in sizes.items() if path != 'b' for index in range(count)
            ]
            assert await self.read(shares, 'a', recursive=False) == [['a\\0.mp3']]
            assert await self.read(shares, 'c') == []

    async def test_not_too_many_bytes_at_a_time(self, s: Service, open_shares: Opener, monkeypatch):
        """The names of a user can be long"""
        async with await open_shares() as shares:
            sent = [directory(f'x\\{name}') for name in 'abcdefgh']
            await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request(sent))
            parts = [(await shares._opened._file.parts(f'x\\{name}', locked=False))[0] for name in 'abcdefgh']
            assert all(part.size > 0 for part in parts)

            monkeypatch.setattr(remote_lists, 'READ_BYTES', parts[0].size * 3)
            found = await self.read(shares, 'x')

        assert [len(batch) for batch in found] == [3, 3, 2]

    async def test_files_that_cannot_be_read(self, s: Service, open_shares: Opener, monkeypatch):
        async with await open_shares() as shares:
            await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([directory('a')]))
            monkeypatch.setattr(remote_lists, '_files', damaged)

            with pytest.raises(PeerError, match='the files of a cannot be read'):
                await self.read(shares, 'a')

    async def test_a_list_that_is_closed(self, s: Service, open_shares: Opener):
        shares = await open_shares()
        await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([directory('a')]))
        await shares.close()

        with pytest.raises(AioSlskError, match='closed'):
            await self.read(shares, 'a')


def damaged(part: object) -> None:
    raise ProtocolError('damaged')
