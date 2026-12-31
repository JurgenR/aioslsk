"""Answering the searches of others, with the real index"""

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace

import pytest

from aioslsk._core.search import responder
from aioslsk._core.search.responder import IncomingSearch, SearchOutcome, SearchResponder, SearchSource
from aioslsk._core.shares.replies import UploadLoad
from aioslsk._model.config import SearchConfig, UsersConfig
from aioslsk._model.enums import BlockFlag, ShareAccess
from aioslsk._model.errors import PeerError, StoreError
from aioslsk._model.events import SearchRequestReceived
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from tests.unit.core.shares.test_shares import (  # ruff: ignore[unused-import]
    FRIEND,
    INFO,
    STRANGER,
    Harness,
    database,
    h,
    shared,
)
from tests.unit.core.wire import Wire

LOAD = UploadLoad(has_slots_free=False, average_speed=2**40, queue_size=3)


class Peers:
    """The pool: remembers what each user was sent"""

    def __init__(self) -> None:
        self.limit = 2048
        self.sent: list[tuple[str, m.PeerSearchReply.Request]] = []
        self.unreachable: set[str] = set()
        self.gate = asyncio.Event()
        self.gate.set()
        self.connecting = 0
        self.turn = asyncio.Event()
        """Set when nothing else is sent over the connections"""
        self.turn.set()
        self.waiting = 0

    async def get(self, username: str):
        self.connecting += 1
        try:
            await self.gate.wait()

        finally:
            self.connecting -= 1

        if username in self.unreachable:
            raise PeerError("unreachable")

        return Connection(self, username)

    def busy(self, connection):
        return nullcontext()


class Connection:
    def __init__(self, peers: Peers, username: str) -> None:
        self.peers = peers
        self.username = username

    async def send_serialized(self, data: bytes, *, valid: Callable[[], bool]) -> bool:
        self.peers.waiting += 1
        try:
            await self.peers.turn.wait()

        finally:
            self.peers.waiting -= 1

        if not valid():
            return False

        self.peers.sent.append((self.username, m.PeerSearchReply.Request.deserialize(0, data)))
        return True


class Searched:
    def __init__(self, h: Harness, clock: ManualClock) -> None:
        self.h = h
        self.clock = clock
        self.peers = Peers()
        self.events: list[object] = []
        self.wire = Wire(clock, h.scope)
        self.responder = SearchResponder(
            h.queries,
            self.peers,  # type: ignore[arg-type]
            ConfigView(lambda: h.config.search),
            self.events.append,
            h.scope,
            clock,
            lambda: LOAD,
        )
        self.responder.register_handlers(self.wire.router)
        self.responder.session_started(INFO)

    def search(self, query: str, ticket: int = 1, username: str = STRANGER) -> None:
        self.responder.handle(IncomingSearch(username, ticket, query, SearchSource.DISTRIBUTED))

    def count(self, outcome: SearchOutcome) -> int:
        return self.responder.counts[SearchSource.DISTRIBUTED, outcome]

    @property
    def files(self) -> list[str]:
        """What the only reply has"""
        (reply,) = self.peers.sent
        return sorted(file.filename for file in reply[1].results)


@pytest.fixture
def s(h: Harness, clock: ManualClock) -> Searched:
    return Searched(h, clock)


class TestAnswering:
    async def test_the_results_are_sent(self, s: Searched):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'a\\song.MP3', 'other')

        await s.wire.receive(m.FileSearch.Response(STRANGER, 7, 'song'))
        await s.h.settle()

        username, reply = s.peers.sent[0]
        assert (username, reply.username, reply.ticket) == (STRANGER, INFO.username, 7)
        assert [(f.filename, f.filesize, f.extension) for f in reply.results] == [('Music\\a\\song.MP3', 10, 'mp3')]
        assert (reply.has_slots_free, reply.avg_speed, reply.queue_size) == (False, 2**32 - 1, 3)
        assert not reply.locked_results
        assert s.events == [SearchRequestReceived(STRANGER, 'song', 1)]
        assert s.responder.counts == {(SearchSource.SERVER, SearchOutcome.ANSWERED): 1}
        # The same bytes as the messages make, apart from the compression
        assert m.PeerSearchReply.Request.deserialize(0, reply.serialize()) == reply

    async def test_nothing_is_sent_when_nothing_is_found(self, s: Searched):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')

        s.search('missing')
        await s.h.settle()

        assert s.peers.sent == []
        assert s.events == [SearchRequestReceived(STRANGER, 'missing', 0)]

    async def test_locked_files_are_apart(self, s: Searched):
        await s.h.open(shared('/Music'), shared('/Private', access=ShareAccess.FRIENDS), reveal_locked=True)
        await s.h.add('/Music', 'song')
        await s.h.add('/Private', 'song')

        s.search('song')
        await s.h.settle()

        assert s.files == ['Music\\song']
        assert [f.filename for f in s.peers.sent[0][1].locked_results] == ['Private\\song']

    async def test_the_most_results(self, s: Searched):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', *[f'{number} song' for number in range(5)])
        s.h.apply(replace(s.h.config, search=SearchConfig(max_results=2)))

        s.search('song')
        await s.h.settle()

        assert len(s.files) == 2

    async def test_phrases_that_the_server_excludes(self, s: Searched):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'a\\song', 'Bad Word\\song')

        # Also in what the path starts with, and an empty one says nothing
        await s.wire.receive(m.ExcludedSearchPhrases.Response(['bad WORD', '']))
        s.search('song')
        await s.h.settle()
        assert s.files == ['Music\\a\\song']

        await s.wire.receive(m.ExcludedSearchPhrases.Response(['music\\a']))
        s.search('song', ticket=2)
        await s.h.settle()
        assert [f.filename for f in s.peers.sent[1][1].results] == ['Music\\Bad Word\\song']

    async def test_somebody_who_cannot_be_reached(self, s: Searched):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        s.peers.unreachable.add(STRANGER)

        s.search('song')
        s.search('song', username=FRIEND)
        await s.h.settle()

        assert [username for username, _ in s.peers.sent] == [FRIEND]
        assert (s.count(SearchOutcome.ANSWERED), s.count(SearchOutcome.NOT_SENT)) == (1, 1)

    async def test_a_search_that_fails_does_not_stop_the_next(self, s: Searched, monkeypatch: pytest.MonkeyPatch):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        find = s.h.queries.find_files

        async def fail(*args, **kwargs):
            monkeypatch.setattr(s.h.queries, 'find_files', find)
            raise StoreError("broken")

        monkeypatch.setattr(s.h.queries, 'find_files', fail)
        s.search('song', 1)
        s.search('song', 2)
        await s.h.settle()

        assert [reply.ticket for _, reply in s.peers.sent] == [2]
        assert s.count(SearchOutcome.FAILED) == 1

    @pytest.mark.parametrize('blocked', [False, True])
    async def test_access_that_is_taken_while_connecting(self, s: Searched, blocked: bool):
        await s.h.open(shared('/Private', access=ShareAccess.FRIENDS))
        await s.h.add('/Private', 'song')
        s.peers.gate.clear()
        s.search('song', username=FRIEND)
        while not s.peers.connecting:
            await asyncio.sleep(0)

        friends = frozenset({FRIEND})
        users = UsersConfig(friends=friends, blocked={FRIEND: BlockFlag.SHARES}) if blocked else UsersConfig()
        s.h.apply(replace(s.h.config, users=users))
        s.peers.gate.set()
        await s.h.settle()

        assert s.peers.sent == []

    async def test_every_answer_is_sent_however_many_wait(self, s: Searched, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(responder, 'MAX_WAITING', 1000)
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        s.responder._connecting = asyncio.Semaphore(5)
        s.peers.gate.clear()
        for ticket in range(30):
            s.search('song', ticket)

        while len(s.events) < 30:
            await asyncio.sleep(0)

        assert s.peers.connecting <= 5
        assert s.count(SearchOutcome.ANSWERED) == 0
        await s.clock.advance(3600)
        s.peers.gate.set()
        await s.h.settle()

        assert sorted(reply.ticket for _, reply in s.peers.sent) == list(range(30))

    async def test_connections_are_left_for_others(self, s: Searched):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        s.peers.limit = 6
        s.responder.session_started(INFO)
        s.peers.gate.clear()
        for ticket in range(10):
            s.search('song', ticket)

        while len(s.events) < 10:
            await asyncio.sleep(0)

        assert s.peers.connecting == 3
        s.peers.gate.set()
        await s.h.settle()
        assert len(s.peers.sent) == 10

    async def test_no_more_searches_than_can_be_answered(self, s: Searched, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(responder, 'MAX_WAITING', 3)
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        s.responder._answering = asyncio.Semaphore(2)
        s.peers.gate.clear()
        for ticket in range(10):
            s.search('song', ticket)
            while len(s.events) < min(ticket + 1, 2):
                await asyncio.sleep(0)

        # Two on their way and three that wait
        assert len(s.events) == 2
        assert s.count(SearchOutcome.FULL) == 5
        assert len(s.responder._seen) == 5
        s.peers.gate.set()
        await s.h.settle()

        assert sorted(reply.ticket for _, reply in s.peers.sent) == list(range(5))
        assert not s.responder._answering.locked()


@pytest.fixture(params=['connecting', 'sending'])
def hold(request: pytest.FixtureRequest, s: Searched):
    """Holds an answer at a place where it can wait for minutes"""
    gate = s.peers.gate if request.param == 'connecting' else s.peers.turn

    async def reached() -> None:
        while not (s.peers.connecting or s.peers.waiting):
            await asyncio.sleep(0)

    gate.clear()
    return gate, reached


class TestChangesBeforeItIsSent:
    """What is sent is what the user may see at that moment"""

    async def test_a_directory_that_becomes_private(self, s: Searched, hold):
        gate, reached = hold
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'private\\song', 'public\\song')
        s.search('song')
        await reached()

        s.h.change(shared('/Music'), shared('/Music/private', access=ShareAccess.FRIENDS))
        await s.h.shares.updated()
        assert not s.h.finds('Music\\private\\song')
        gate.set()
        await s.h.settle()

        assert s.files == ['Music\\public\\song']

    async def test_a_private_directory_that_is_only_shown(self, s: Searched, hold):
        gate, reached = hold
        await s.h.open(shared('/Music'), reveal_locked=True)
        await s.h.add('/Music', 'private\\song', 'public\\song')
        s.search('song')
        await reached()

        private = shared('/Music/private', access=ShareAccess.FRIENDS)
        s.h.change(shared('/Music'), private, reveal_locked=True)
        await s.h.shares.updated()
        await s.h.add('/Music/private', 'song')
        gate.set()
        await s.h.settle()

        assert s.files == ['Music\\public\\song']
        assert [f.filename for f in s.peers.sent[0][1].locked_results] == ['Music\\private\\song']

    async def test_another_alias(self, s: Searched, hold):
        gate, reached = hold
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        s.search('song')
        await reached()

        s.h.change(shared('/Music', alias='Other'))
        gate.set()
        await s.h.settle()

        assert s.files == ['Other\\song']

    async def test_a_friend_who_is_removed(self, s: Searched, hold):
        gate, reached = hold
        await s.h.open(shared('/Music', access=ShareAccess.FRIENDS))
        await s.h.add('/Music', 'song')
        s.search('song', username=FRIEND)
        await reached()

        s.h.apply(replace(s.h.config, users=UsersConfig()))
        gate.set()
        await s.h.settle()

        assert s.peers.sent == []
        assert s.count(SearchOutcome.NOT_SENT) == 1

    async def test_phrases_that_the_server_excludes_now(self, s: Searched, hold):
        gate, reached = hold
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'bad song', 'good song')
        s.search('song')
        await reached()

        await s.wire.receive(m.ExcludedSearchPhrases.Response(['bad']))
        gate.set()
        await s.h.settle()

        assert s.files == ['Music\\good song']

    @pytest.mark.parametrize('again', [False, True])
    async def test_the_end_of_the_session(self, s: Searched, hold, again: bool):
        gate, reached = hold
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        s.search('song')
        await reached()

        s.responder.session_ended()
        if again:
            s.responder.session_started(INFO)

        gate.set()
        await s.h.settle()

        assert s.peers.sent == []

    async def test_a_scan_does_not_matter(self, s: Searched, hold):
        gate, reached = hold
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        s.search('song')
        await reached()

        await s.h.add('/Music', 'another song')
        gate.set()
        await s.h.settle()

        assert s.files == ['Music\\song']

    async def test_the_end_of_the_session_during_the_search(self, s: Searched, monkeypatch: pytest.MonkeyPatch):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')
        find = s.h.queries.find_files

        async def ending(*args, **kwargs):
            found = await find(*args, **kwargs)
            s.responder.session_ended()
            return found

        monkeypatch.setattr(s.h.queries, 'find_files', ending)
        s.search('song')
        await s.h.settle()

        assert (s.peers.sent, s.events) == ([], [])


class TestTakingIn:
    @pytest.fixture(autouse=True)
    async def files(self, s: Searched):
        await s.h.open(shared('/Music'))
        await s.h.add('/Music', 'song')

    async def test_the_queue_is_full(self, s: Searched, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(responder, 'MAX_WAITING', 3)
        for ticket in range(5):
            s.search('song', ticket)

        await s.h.settle()

        assert sorted(reply.ticket for _, reply in s.peers.sent) == [0, 1, 2]
        assert s.count(SearchOutcome.FULL) == 2

    async def test_one_that_waited_too_long(self, s: Searched, monkeypatch: pytest.MonkeyPatch):
        find, gate = s.h.queries.find_files, asyncio.Event()

        async def slow(*args, **kwargs):
            await gate.wait()
            return await find(*args, **kwargs)

        monkeypatch.setattr(s.h.queries, 'find_files', slow)
        s.search('song', 1)
        s.search('song', 2)
        await s.clock.advance(responder.MAX_WAIT + 1)
        s.search('song', 3)
        gate.set()
        await s.h.settle()

        # Each is sent by itself, in any order
        assert sorted(reply.ticket for _, reply in s.peers.sent) == [1, 3]
        assert s.count(SearchOutcome.EXPIRED) == 1

    async def test_the_same_search_from_another_way(self, s: Searched):
        s.search('song', 1)
        s.search('song', 1)
        s.search('song', 1, username=FRIEND)
        await s.h.settle()
        assert len(s.peers.sent) == 2
        assert s.count(SearchOutcome.DUPLICATE) == 1

        await s.clock.advance(responder.DUPLICATE_INTERVAL)
        s.search('song', 1)
        await s.h.settle()
        assert len(s.peers.sent) == 3
        assert len(s.responder._seen) == 1

    @pytest.mark.parametrize('query', ['', '-song', 'x' * 501, 'a ' * 51])
    async def test_a_query_that_is_not_answered(self, s: Searched, query: str):
        s.search(query)
        await s.h.settle()

        assert s.count(SearchOutcome.INVALID) == 1
        assert s.events == []

    async def test_a_blocked_user_and_ourselves(self, s: Searched):
        s.h.apply(replace(s.h.config, users=UsersConfig(blocked={STRANGER: BlockFlag.SHARES})))

        s.search('song')
        s.search('song', username=INFO.username)
        await s.h.settle()

        assert (s.events, s.peers.sent, len(s.responder.counts)) == ([], [], 0)

    async def test_the_end_of_the_session(self, s: Searched):
        await s.wire.receive(m.ExcludedSearchPhrases.Response(['song']))
        s.search('song', 1)
        s.responder.session_ended()
        s.search('song', 2)
        await s.h.settle()
        assert (s.events, s.peers.sent) == ([], [])

        # The phrases and the searches that were seen are of the old session
        s.responder.session_started(INFO)
        s.search('song', 1)
        await s.h.settle()
        assert len(s.peers.sent) == 1

    async def test_what_is_dropped_is_logged_once_a_minute(
        self, s: Searched, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        caplog.set_level('INFO', logger=responder.__name__)
        monkeypatch.setattr(responder, 'MAX_WAITING', 0)

        def lines() -> int:
            return sum('exceed capacity' in record.message for record in caplog.records)

        for ticket in range(5):
            s.search('song', ticket)
        assert lines() == 1

        await s.clock.advance(responder.LOG_INTERVAL)
        s.search('song', 6)
        assert lines() == 2


@pytest.mark.parametrize('field', ['max_results', 'candidate_budget'])
def test_the_settings_are_checked(field: str):
    with pytest.raises(ValueError):
        SearchConfig(**{field: 0})
