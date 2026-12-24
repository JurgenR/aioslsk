"""Our own searches, the wishlist and what the application sees of them"""

import asyncio
from dataclasses import replace
import threading

import pytest

from aioslsk._api.config_holder import ConfigHolder
from aioslsk._api.run import RunAccess
from aioslsk._api.search import Search, Searches
from aioslsk._core.search import service
from aioslsk._core.search.service import SearchService
from aioslsk._core.session import SessionInfo
from aioslsk._model.config import Config, Credentials, SearchConfig, WishlistEntry
from aioslsk._model.enums import SearchFinishReason, SearchKind
from aioslsk._model.errors import ClientStoppedError, NotConnectedError
from aioslsk._model.events import SearchEvent, SearchFinished, SearchResultReceived, SearchStarted
from aioslsk._model.shares import AudioAttributes, RemoteFile
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk._util.tickets import TicketGenerator
from aioslsk.protocol import messages as m
from aioslsk.protocol.primitives import Attribute, FileData
from tests.unit.core.wire import Wire
from tests.waiting import eventually, let_the_loop_run

INFO = SessionInfo('me', 'hello', '127.0.0.1', None)
INTERVAL = 600


def reply(ticket: int, *names: str, locked: tuple[str, ...] = ()) -> m.PeerSearchReply.Request:
    def data(name: str) -> FileData:
        return FileData(1, name, 10, '', [Attribute(0, 320)])

    return m.PeerSearchReply.Request(
        username='whatever',
        ticket=ticket,
        results=[data(name) for name in names],
        has_slots_free=True,
        avg_speed=5,
        queue_size=2,
        locked_results=[data(name) for name in locked],
    )


class Harness:
    def __init__(self, scope: TaskScope, clock: ManualClock) -> None:
        self.clock = clock
        self.scope = scope
        self.events: list[object] = []
        self.idle: list[object] = []
        self.running = True
        self.wire = Wire(clock, scope)
        self.holder = ConfigHolder(Config(Credentials('me', 'x')), lambda event: None, strict=True)
        self.searches = SearchService(
            self.wire.link,
            self,
            TicketGenerator(),
            ConfigView(lambda: self.holder.current.search),
            self.events.append,
            scope,
        )
        self.searches.register_handlers(self.wire.router)
        self.searches.session_started(INFO)
        access = RunAccess(lambda: self, lambda: self.running)
        self.api = Searches(access, self.holder.mutate_config, lambda: self.holder.current)

    def close_if_idle(self, connection) -> bool:
        self.idle.append(connection.username)
        return True

    async def configure(self, **fields) -> None:
        config = self.holder.current
        await self.holder.update_config(replace(config, search=replace(config.search, **fields)))

    async def answer(self, search: Search, username: str = 'bob', *names: str) -> None:
        await self.wire.receive_from_peer(username, reply(search.id, *(names or ('Music\\song.MP3',))))

    @property
    def finished(self) -> list[tuple[str, SearchFinishReason]]:
        return [(event.search.query, event.reason) for event in self.events if isinstance(event, SearchFinished)]

    @property
    def wished(self) -> list[str]:
        return [message.query for message in self.wire.link.sent if isinstance(message, m.WishlistSearch.Request)]


@pytest.fixture
def h(scope: TaskScope, clock: ManualClock) -> Harness:
    return Harness(scope, clock)


class TestStarting:
    async def test_each_kind_has_its_message(self, h: Harness):
        everybody = await h.api.start('song')
        room = await h.api.start('song', room='jazz')
        user = await h.api.start('song', user='bob')

        assert h.wire.link.sent == [
            m.FileSearch.Request(everybody.id, 'song'),
            m.RoomSearch.Request('jazz', room.id, 'song'),
            m.UserSearch.Request('bob', user.id, 'song'),
        ]
        assert [s.kind for s in h.api.active] == [SearchKind.GLOBAL, SearchKind.ROOM, SearchKind.USER]
        assert (room.room, user.username) == ('jazz', 'bob')
        assert h.api.active == (everybody, room, user)
        assert len({everybody, h.api.active[0]}) == 1
        assert all(isinstance(event, SearchStarted) for event in h.events)

    async def test_what_cannot_be_searched(self, h: Harness):
        for arguments in (
            {'query': ' '},
            {'query': 'song', 'room': 'a', 'user': 'b'},
            {'query': 'song', 'timeout': 0},
            {'query': 'song', 'timeout': float('nan')},
        ):
            with pytest.raises(ValueError):
                await h.api.start(**arguments)

        assert (h.wire.link.sent, h.events, h.api.active) == ([], [], ())

    async def test_without_a_connection(self, h: Harness):
        h.wire.link.fail = True
        with pytest.raises(NotConnectedError):
            await h.api.start('song')

        h.running = False
        with pytest.raises(ClientStoppedError):
            await h.api.start('song')

        assert (h.events, h.api.active) == ([], ())


class TestResults:
    async def test_what_a_user_has(self, h: Harness):
        search = await h.api.start('song')

        await h.wire.receive_from_peer('bob', reply(search.id, 'Music\\song.MP3', locked=('x\\y',)))

        (result,) = search.results
        attributes = AudioAttributes(bitrate=320)
        # The name of the connection counts, not the one in the message
        assert result.username == 'bob'
        assert result.files == (RemoteFile('Music\\song.MP3', 10, 'mp3', attributes),)
        assert result.locked == (RemoteFile('x\\y', 10, '', attributes),)
        assert (result.has_free_slots, result.average_speed, result.queue_size) == (True, 5, 2)
        assert h.events[-1] == SearchResultReceived(search.id, result)

    async def test_what_is_not_a_result(self, h: Harness):
        search = await h.api.start('song', user='bob')

        await h.wire.receive_from_peer('bob', reply(search.id + 1, 'song'))
        await h.wire.receive_from_peer('eve', reply(search.id, 'song'))
        await h.wire.receive_from_peer('bob', reply(search.id))
        await search.close()
        await h.answer(search)

        assert search.results == ()

    async def test_a_large_reply(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(service, 'MAX_FILES_ON_LOOP', 1)
        search = await h.api.start('song')

        await h.answer(search, 'bob', 'a', 'b', 'c')
        await eventually(lambda: bool(search.results))

        assert [file.remote_path for file in search.results[0].files] == ['a', 'b', 'c']

    async def test_what_comes_after_the_most_is_counted(self, h: Harness):
        await h.configure(max_kept_results=2)
        search = await h.api.start('song')
        for name in 'abcd':
            await h.answer(search, name)

        assert ([result.username for result in search.results], search.dropped) == (['a', 'b'], 2)
        assert sum(isinstance(event, SearchResultReceived) for event in h.events) == 2

    async def test_what_is_not_kept_is_not_read(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        read: list[int] = []

        def remote_files(files):
            read.append(len(files or ()))
            return remote_files_of_before(files)

        remote_files_of_before = service.remote_files
        monkeypatch.setattr(service, 'remote_files', remote_files)
        monkeypatch.setattr(service, 'MAX_FILES_ON_LOOP', 2)
        await h.configure(max_kept_results=1)
        search = await h.api.start('song')

        # The second and third come while the first is read in a thread
        for username in ('a', 'b', 'c'):
            await h.answer(search, username, '1', '2', '3')

        await eventually(lambda: bool(search.results) and len(h.scope) == 0)
        await h.answer(search, 'd')

        assert ([result.username for result in search.results], search.dropped) == (['a'], 3)
        assert sum(read) == 3

    async def test_fewer_are_kept_than_when_it_came(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(service, 'MAX_FILES_ON_LOOP', 1)
        reading = threading.Event()

        def remote_files(files):
            assert reading.wait(10)
            return remote_files_of_before(files)

        remote_files_of_before = service.remote_files
        monkeypatch.setattr(service, 'remote_files', remote_files)
        await h.configure(max_kept_results=2)
        search = await h.api.start('song')
        for username in ('a', 'b'):
            await h.answer(search, username, '1', '2')

        await h.configure(max_kept_results=1)
        reading.set()
        await eventually(lambda: len(h.scope) == 0)

        assert (len(search.results), search.dropped) == (1, 1)
        assert sum(isinstance(event, SearchResultReceived) for event in h.events) == 1
        # What is kept already stays
        await h.configure(max_kept_results=2)
        await h.answer(search, 'c')
        await h.configure(max_kept_results=1)
        assert len(search.results) == 2

    async def test_a_large_reply_takes_one_place(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(service, 'MAX_FILES_ON_LOOP', 2)
        await h.configure(max_kept_results=2)
        search = await h.api.start('song')
        await h.answer(search, 'a', '1', '2', '3')
        await eventually(lambda: bool(search.results))
        await h.answer(search, 'b')

        assert ([result.username for result in search.results], search.dropped) == (['a', 'b'], 0)

    async def test_an_empty_reply_is_not_counted(self, h: Harness):
        await h.configure(max_kept_results=1)
        search = await h.api.start('song')
        await h.answer(search, 'a')
        await h.wire.receive_from_peer('b', reply(search.id))

        assert search.dropped == 0

    async def test_the_connection_is_closed_unless_more_can_come(self, h: Harness):
        one = await h.api.start('one')
        await h.answer(one, 'a')
        two = await h.api.start('two')
        await h.answer(one, 'b')
        await two.close()
        await h.answer(one, 'c')

        assert h.idle == ['a', 'c']


class TestWaiting:
    async def test_the_loop_gives_every_result_until_the_timeout(self, h: Harness):
        search = await h.api.start('song', timeout=15)
        await h.answer(search, 'before')

        async def read() -> list[str]:
            return [result.username async for result in search]

        readers = [asyncio.create_task(read()) for _ in range(2)]
        await let_the_loop_run()
        for name in ('x', 'y', 'z'):
            await h.answer(search, name)

        await h.clock.advance(14)
        assert search.active
        await h.clock.advance(1)

        assert await asyncio.gather(*readers) == [['before', 'x', 'y', 'z']] * 2
        assert not search.active
        assert await read() == ['before', 'x', 'y', 'z']
        assert h.finished == [('song', SearchFinishReason.TIMEOUT)]

    async def test_leaving_the_block_ends_it(self, h: Harness):
        async with await h.api.start('song', timeout=15) as search:
            await h.answer(search)
            async for _ in search:
                break

        await search.close()
        await h.clock.advance(20)
        assert h.finished == [('song', SearchFinishReason.CLOSED)]
        assert len(search.results) == 1
        assert len(h.scope) == 0

    async def test_collecting(self, h: Harness):
        search = await h.api.start('song', timeout=15)
        some = asyncio.create_task(search.collect(max_results=2))
        everything = asyncio.create_task(search.collect())
        for name in 'abc':
            await h.answer(search, name)

        assert [result.username for result in await some] == ['a', 'b']
        assert not everything.done()
        await h.clock.advance(15)
        assert len(await everything) == 3
        assert len(await search.collect(max_results=9)) == 3
        with pytest.raises(ValueError):
            await search.collect(max_results=0)

    async def test_the_client_stops(self, h: Harness):
        search = await h.api.start('song')
        waiting = asyncio.create_task(search.collect())
        await let_the_loop_run()

        h.searches.session_ended()
        await h.answer(search)
        assert search.active  # losing the server does not end it

        h.searches.stop()
        assert len(await waiting) == 1
        assert h.finished == [('song', SearchFinishReason.CLIENT_STOPPED)]
        assert h.api.active == ()


class TestWishlist:
    async def test_the_entries(self, h: Harness):
        wishlist = h.api.wishlist
        await wishlist.add('a')
        await wishlist.add('b')
        await wishlist.set_enabled('a', False)
        await wishlist.add('a')
        assert wishlist.entries == (WishlistEntry('a', False), WishlistEntry('b'))

        await wishlist.remove('a')
        await wishlist.remove('missing')
        assert wishlist.entries == h.holder.current.search.wishlist == (WishlistEntry('b'),)

        for call in (wishlist.set_enabled('missing', True), wishlist.add(' ')):
            with pytest.raises(ValueError):
                await call

    async def test_a_round_ends_the_one_before(self, h: Harness):
        await h.configure(wishlist=[WishlistEntry('a'), WishlistEntry('off', False), WishlistEntry('b')])
        mine = await h.api.start('mine')

        await h.wire.receive(m.WishlistInterval.Response(INTERVAL))
        await let_the_loop_run()
        assert h.wished == ['a', 'b']
        assert [search.kind for search in h.api.active[1:]] == [SearchKind.WISHLIST] * 2
        await h.answer(h.api.active[1])
        assert isinstance(h.events[-1], SearchResultReceived)

        await h.api.wishlist.remove('a')
        await h.clock.advance(INTERVAL)

        assert h.wished == ['a', 'b', 'b']
        assert h.finished == [('a', SearchFinishReason.TIMEOUT), ('b', SearchFinishReason.TIMEOUT)]
        assert [search.query for search in h.api.active] == ['mine', 'b']
        assert mine.active

    async def test_it_waits_for_the_next_session(self, h: Harness):
        await h.configure(wishlist=[WishlistEntry('a')])
        await h.wire.receive(m.WishlistInterval.Response(INTERVAL))
        await let_the_loop_run()

        h.searches.session_ended()
        await h.clock.advance(INTERVAL * 3)
        assert h.wished == ['a']

        h.searches.session_started(INFO)
        await h.wire.receive(m.WishlistInterval.Response(INTERVAL))
        await let_the_loop_run()
        assert h.wished == ['a', 'a']

    async def test_an_interval_of_nothing(self, h: Harness):
        await h.configure(wishlist=[WishlistEntry('a')])
        await h.wire.receive(m.WishlistInterval.Response(0))
        await h.clock.advance(service.DEFAULT_WISHLIST_INTERVAL - 1)
        assert h.wished == ['a']

        await h.clock.advance(1)
        assert h.wished == ['a', 'a']


@pytest.mark.parametrize(
    'fields',
    [
        {'max_kept_results': 0},
        {'wishlist': [WishlistEntry('a'), WishlistEntry('a', False)]},
        {'wishlist': 'song'},
    ],
)
def test_the_settings_are_checked(fields: dict):
    with pytest.raises(ValueError):
        SearchConfig(**fields)


def test_events_are_search_events():
    assert all(issubclass(kind, SearchEvent) for kind in (SearchStarted, SearchResultReceived, SearchFinished))
