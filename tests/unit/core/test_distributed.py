"""The parent, the children and the searches that are passed on"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable

import pytest

from aioslsk._core import distributed as module
from aioslsk._core.distributed import (
    CANDIDATE_TIMEOUT,
    PARENT_SEARCH_TIMEOUT,
    Distributed,
    ParentParameters,
    Position,
)
from aioslsk._core.search.responder import IncomingSearch, SearchSource
from aioslsk._core.session import SessionInfo
from aioslsk._model.distributed import DistributedSnapshot
from aioslsk._model.errors import PeerError
from aioslsk._transport.connection import MessageConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.decoder import Decoder
from aioslsk._transport.errors import ConnectionLost, ConnectionOverloaded
from aioslsk._transport.types import CloseReason, Endpoint, PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel, decode_distributed
from aioslsk.protocol.primitives import MessageDataclass, PotentialParent
from tests.unit.core.users.helpers import INFO
from tests.unit.core.wire import Wire
from tests.unit.transport.helpers import socket_pair
from tests.waiting import eventually, let_the_loop_run

ME = INFO.username
LEVEL = m.DistributedBranchLevel.Request
ROOT = m.DistributedBranchRoot.Request
DEPTH = m.DistributedChildDepth.Request
ACCEPT = m.AcceptChildren.Request
SEARCH = m.DistributedSearchRequest.Request(0x31, 'searcher', 7, 'some song')
FAST = 100 * 1024 * 5
"""The speed for 100 children, with the default ratio"""


APPLICATION_MESSAGES = [
    pytest.param(b'\x03\x30\0\0\0' + SEARCH.serialize()[9:], id='same contents as a search'),
    pytest.param(b'\x03\x30\0\0\0\xff\xfe\xe9', id='cannot be a search'),
    pytest.param(b'\x03\x30\0\0\0', id='no contents'),
]


def embedded(message: MessageDataclass) -> m.EmbeddedDistributedMessage.Response:
    return m.EmbeddedDistributedMessage.Response(message.serialize()[4:])


def framed(contents: bytes) -> bytes:
    return len(contents).to_bytes(4, 'little') + contents


class Peer(MessageConnection):
    """A connection to a user: gives what the test says, records what is sent"""

    def __init__(self, username: str) -> None:
        self.host, self.port = '10.0.0.1', 2234
        self.username = username
        self.kind = Channel.DISTRIBUTED
        self.generation = 0
        self.closed = asyncio.get_running_loop().create_future()
        self.incoming: asyncio.Queue[object] = asyncio.Queue()
        self.sent: list[object] = []
        self.frames_sent: list[bytes] = []
        self.overloaded = False

    def __repr__(self) -> str:
        return f'<Peer {self.username}>'

    async def frames(self):
        while True:
            message = await self.incoming.get()
            if message is None:
                return

            if isinstance(message, Exception):
                raise message

            if isinstance(message, bytes):
                yield decode_distributed(message), message

            else:
                yield message, message.serialize()

    def send_nowait(self, *messages) -> None:
        if self.closed.done():
            raise ConnectionLost(self.closed.result())

        if self.overloaded:
            raise ConnectionOverloaded(1, 1)

        # What is passed on is serialized already
        self.sent.extend(decode_distributed(item) if isinstance(item, bytes) else item for item in messages)
        self.frames_sent.extend(item for item in messages if isinstance(item, bytes))

    def abort(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        if not self.closed.done():
            self.closed.set_result(reason)
            self.incoming.put_nowait(None)

    async def close(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        self.abort(reason)

    def take(self) -> list[object]:
        sent, self.sent = self.sent, []
        return sent


class Connector:
    def __init__(self) -> None:
        self.calls: list[tuple[str, PeerKind, Endpoint | None]] = []
        self.peers: dict[str, asyncio.Future[Peer]] = {}

    async def connect(self, username: str, kind: PeerKind, *, address: Endpoint | None = None) -> Peer:
        self.calls.append((username, kind, address))
        future = self.peers[username] = asyncio.get_running_loop().create_future()
        return await future


class Harness:
    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.wire = Wire(clock, scope)
        self.connector = Connector()
        self.log: list[object] = []
        self.distributed = Distributed(self.wire.link, self.connector, self, self.wire.router, scope, clock)
        self.distributed.register_handlers(self.wire.router)

    def handle(self, search: IncomingSearch) -> None:
        self.log.append(search)

    def told(self) -> list[object]:
        sent, self.wire.link.sent = self.wire.link.sent, []
        return sent

    async def offer(self, *names: str) -> None:
        entries = [PotentialParent(name, '1.2.3.4', 2234) for name in names]
        await self.wire.receive(m.PotentialParents.Response(entries))
        await let_the_loop_run()

    async def connected(self, name: str) -> Peer:
        """The connect to a user that was offered succeeds"""
        peer = Peer(name)
        self.connector.peers[name].set_result(peer)
        await let_the_loop_run()
        return peer

    async def say(self, peer: Peer, *messages: object) -> None:
        for message in messages:
            peer.incoming.put_nowait(message)

        await let_the_loop_run()

    async def parent(self, name: str = 'parent', level: int = 1, root: str = 'root') -> Peer:
        await self.offer(name)
        peer = await self.connected(name)
        await self.say(peer, LEVEL(level), ROOT(root), SEARCH)
        assert self.distributed.parent == name
        self.log.clear()
        return peer

    async def child(self, name: str = 'child') -> Peer:
        peer = Peer(name)
        self.distributed.accept(IncomingPeer(name, PeerKind.DISTRIBUTED, peer, 1, indirect=False))
        await let_the_loop_run()
        return peer


@pytest.fixture
async def h(clock: ManualClock, scope: TaskScope):
    harness = Harness(clock, scope)
    harness.distributed.session_started(INFO)
    yield harness
    await harness.distributed.close()
    await let_the_loop_run()
    assert len(harness.distributed) == 0


def place(level: int, root: str, looking: bool) -> list[object]:
    return [m.BranchLevel.Request(level), m.BranchRoot.Request(root), m.ToggleParentSearch.Request(looking)]


class TestParent:
    async def test_a_session_starts_as_a_root_that_looks_for_a_parent(self, h: Harness):
        assert h.told() == place(0, ME, True)

    async def test_the_users_that_the_server_names_are_connected_to(self, h: Harness):
        await h.offer('alice', 'bob', ME, 'alice')

        address = Endpoint('1.2.3.4', 2234)
        assert h.connector.calls == [
            ('alice', PeerKind.DISTRIBUTED, address),
            ('bob', PeerKind.DISTRIBUTED, address),
        ]

    async def test_no_more_than_the_limit_are_tried(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(module, 'MAX_TRIES', 3)
        await h.offer('a', 'b')
        await h.connected('a')

        await h.offer('c', 'd', 'e')

        assert [call[0] for call in h.connector.calls] == ['a', 'b', 'c']

    @pytest.mark.parametrize(
        'search', [SEARCH, m.DistributedServerSearchRequest.Request(3, 0x31, 'searcher', 7, 'some song')]
    )
    async def test_the_first_that_gives_a_search_is_the_parent(self, h: Harness, search: object):
        child = await h.child()
        await h.offer('alice', 'bob', 'carol')
        alice, bob = await h.connected('alice'), await h.connected('bob')
        h.told()
        child.take()

        await h.say(alice, LEVEL(2), ROOT('root'))
        await h.say(bob, LEVEL(4), ROOT('root'))
        assert h.distributed.parent is None
        assert h.told() == child.take() == []
        assert not alice.closed.done()

        await h.say(bob, search)

        assert h.distributed.parent == 'bob'
        assert h.distributed.position == Position('root', 5)
        assert h.told() == place(5, 'root', False)
        assert child.take() == [LEVEL(5), ROOT('root'), SEARCH]
        assert h.log == [IncomingSearch('searcher', 7, 'some song', SearchSource.DISTRIBUTED)]
        assert alice.closed.done()
        assert h.connector.peers['carol'].cancelled()
        assert not child.closed.done()

    @pytest.mark.parametrize('known', [[], [LEVEL(1)], [ROOT('root')]])
    async def test_a_search_before_the_place_is_known_waits_for_the_next(self, h: Harness, known: list[object]):
        await h.offer('alice')
        alice = await h.connected('alice')

        await h.say(alice, *known, SEARCH, LEVEL(1), ROOT('root'))
        assert h.distributed.parent is None
        assert not alice.closed.done()

        await h.say(alice, SEARCH)
        assert h.distributed.parent == 'alice'

    async def test_something_else_that_is_packed_does_not_make_a_parent(self, h: Harness):
        await h.offer('alice')

        await h.say(
            await h.connected('alice'),
            LEVEL(0),
            m.DistributedServerSearchRequest.Request(4, 0x31, 'searcher', 7, 'some song'),
        )

        assert h.distributed.parent is None

    async def test_a_root_only_has_to_tell_its_level(self, h: Harness):
        await h.offer('alice')
        await h.say(await h.connected('alice'), LEVEL(0), SEARCH)

        assert h.distributed.position == Position('alice', 1)

    async def test_a_user_below_us_is_not_the_parent(self, h: Harness):
        await h.offer('alice')
        alice = await h.connected('alice')

        await h.say(alice, LEVEL(1), ROOT(ME))

        assert h.distributed.parent is None
        assert alice.closed.done()

    async def test_a_parent_that_comes_below_us_is_left(self, h: Harness):
        parent = await h.parent()
        h.told()

        await h.say(parent, ROOT(ME))

        assert h.distributed.parent is None
        assert parent.closed.done()
        assert h.told() == place(0, ME, True)

    async def test_a_level_that_cannot_be_is_refused(self, h: Harness):
        await h.offer('alice')
        alice = await h.connected('alice')

        await h.say(alice, LEVEL(2**32 - 1), ROOT('root'))

        assert h.distributed.parent is None
        assert alice.closed.done()

    @pytest.mark.parametrize('said', [[], [LEVEL(1), ROOT('root')], [SEARCH]])
    async def test_a_user_that_does_not_become_the_parent_is_left(
        self, h: Harness, clock: ManualClock, said: list[object]
    ):
        await h.offer('alice')
        alice = await h.connected('alice')
        await h.say(alice, *said)

        await clock.advance(CANDIDATE_TIMEOUT)
        await let_the_loop_run()

        assert alice.closed.result() is CloseReason.TIMEOUT
        assert len(h.distributed) == 0

    @pytest.mark.parametrize('source', ['parent', 'server'])
    async def test_a_parent_that_gives_searches_stays(self, h: Harness, clock: ManualClock, source: str):
        parent = await h.parent()

        for _ in range(3):
            await clock.advance(PARENT_SEARCH_TIMEOUT - 1)
            if source == 'parent':
                await h.say(parent, SEARCH)

            else:
                await h.wire.receive(embedded(SEARCH))

        assert not parent.closed.done()

        await clock.advance(PARENT_SEARCH_TIMEOUT - 1)
        assert not parent.closed.done()
        await clock.advance(1)
        assert parent.closed.result() is CloseReason.TIMEOUT

    async def test_a_parent_without_searches_is_left(self, h: Harness, clock: ManualClock):
        """Whatever else it sends"""
        parent = await h.parent()
        child = await h.child()
        h.told()
        await clock.advance(PARENT_SEARCH_TIMEOUT - 1)
        await h.say(parent, LEVEL(1))
        await h.say(child, SEARCH)

        await clock.advance(1)
        await let_the_loop_run()

        assert parent.closed.result() is CloseReason.TIMEOUT
        assert h.distributed.parent is None
        assert h.told() == place(0, ME, True)
        assert not child.closed.done()

    async def test_a_user_that_cannot_be_reached_can_be_offered_again(self, h: Harness):
        await h.offer('alice')
        h.connector.peers['alice'].set_exception(PeerError("no"))
        await let_the_loop_run()
        assert len(h.distributed) == 0

        await h.offer('alice')

        assert len(h.connector.calls) == 2

    async def test_a_parent_is_enough(self, h: Harness):
        await h.parent()
        await h.offer('alice')

        assert len(h.connector.calls) == 1

    async def test_the_place_of_the_parent_changes(self, h: Harness):
        parent = await h.parent(level=1)
        child = await h.child()
        h.told()
        child.take()

        await h.say(parent, LEVEL(3))
        await h.say(parent, LEVEL(3))

        assert h.told() == [m.BranchLevel.Request(4)]
        assert child.take() == [LEVEL(4)]

        await h.say(parent, ROOT('other'))

        assert h.told() == [m.BranchRoot.Request('other')]
        assert child.take() == [ROOT('other')]

    @pytest.mark.parametrize('end', [None, ConnectionLost(CloseReason.READ_ERROR)])
    async def test_the_parent_is_gone(self, h: Harness, end: object):
        parent = await h.parent()
        child = await h.child()
        h.told()
        child.take()

        await h.say(parent, end)

        assert h.distributed.parent is None
        assert h.told() == place(0, ME, True)
        assert child.take() == [LEVEL(0), ROOT(ME)]

    async def test_a_failure_while_reading_the_parent_looks_for_another(self, clock: ManualClock):
        # Not strict: the failure is what is tested
        scope = TaskScope('lenient', clock=clock)
        h = Harness(clock, scope)
        h.distributed.session_started(INFO)
        parent = await h.parent()
        h.told()

        await h.say(parent, RuntimeError("a bug"))

        assert h.distributed.parent is None
        assert parent.closed.done()
        assert h.told() == place(0, ME, True)
        await h.offer('alice')
        assert h.connector.calls[-1][0] == 'alice'
        await h.distributed.close()
        await scope.close(1)


class TestChildren:
    async def test_a_child_of_a_root_gets_our_name(self, h: Harness):
        child = await h.child()

        assert h.distributed.children == ('child',)
        assert child.sent == [LEVEL(0), ROOT(ME)]

    async def test_a_child_gets_our_place_below_the_parent(self, h: Harness):
        await h.parent(level=1)
        child = await h.child()

        assert child.sent == [LEVEL(2), ROOT('root')]

    async def test_no_more_children_than_our_speed_allows(self, h: Harness):
        h.distributed.speed_changed(ME, 2 * 5 * 1024)
        for name in ('a', 'b'):
            await h.child(name)

        refused = await h.child('c')

        assert refused.closed.done()
        assert h.distributed.children == ('a', 'b')

    async def test_a_child_that_is_gone_makes_place(self, h: Harness):
        h.distributed.speed_changed(ME, 5 * 1024)
        first = await h.child('a')
        await h.say(first, None)

        await h.child('b')

        assert h.distributed.children == ('b',)

    @pytest.mark.parametrize('unused', [0, 1])
    async def test_a_child_that_connects_twice_keeps_the_one_it_uses(self, h: Harness, unused: int):
        """Only the child knows which one that is"""
        h.distributed.speed_changed(ME, 5 * 1024)
        both = [await h.child(), await h.child()]
        assert h.distributed.children == ('child',)
        assert not any(peer.closed.done() for peer in both)

        await h.say(both.pop(unused), None)

        assert h.distributed.children == ('child',)
        assert not both[0].closed.done()
        both[0].take()
        await h.wire.receive(embedded(SEARCH))
        assert both[0].sent == [SEARCH]

    async def test_a_child_with_two_connections_gets_everything_once(self, h: Harness):
        """Version 1.7.6 can close both when it gets our new place on both"""
        both = [await h.child(), await h.child()]
        assert [peer.take() for peer in both] == [[LEVEL(0), ROOT(ME)]] * 2

        await h.wire.receive(embedded(SEARCH))
        assert [peer.take() for peer in both] == [[], [SEARCH]]

        await h.parent()
        assert [peer.take() for peer in both] == [[], [LEVEL(2), ROOT('root'), SEARCH]]

    @pytest.mark.parametrize(('closed', 'expected'), [(0, []), (1, [LEVEL(2), ROOT('root')])])
    async def test_a_child_that_closes_its_newest_connection_gets_our_place(
        self, h: Harness, closed: int, expected: list[object]
    ):
        """It did not get the changes on the connection that is left"""
        both = [await h.child(), await h.child()]
        await h.parent()
        left = both[1 - closed]
        left.take()

        await h.say(both[closed], None)

        assert left.take() == expected
        assert h.distributed.children == ('child',)

    async def test_a_newer_connection_replaces_the_oldest(self, h: Harness):
        """The child can have lost the others without us knowing"""
        h.distributed.speed_changed(ME, 5 * 1024)
        first, second = await h.child(), await h.child()

        third = await h.child()

        assert [peer.closed.done() for peer in (first, second, third)] == [True, False, False]
        assert h.distributed.children == ('child',)
        assert (await h.child('other')).closed.done()
        third.take()
        await h.wire.receive(embedded(SEARCH))
        assert third.sent == [SEARCH]

    async def test_a_new_connection_of_a_child_is_as_deep(self, h: Harness):
        """The child tells its depth again when it changes, not when it connects"""
        first = await h.child()
        await h.say(first, DEPTH(3))
        await h.child()
        h.told()

        await h.say(first, None)

        assert h.told() == []

    @pytest.mark.parametrize('used', [0, 1])
    async def test_the_depth_of_a_child_is_that_of_all_its_connections(self, h: Harness, used: int):
        first = await h.child()
        await h.say(first, DEPTH(3))
        both = [first, await h.child()]
        h.told()

        await h.say(both[used], DEPTH(1))
        assert h.told() == [m.ChildDepth.Request(2)]

        await h.say(both[1 - used], None)
        assert h.told() == []

        await h.say(both[used], None)
        assert h.told() == [m.ChildDepth.Request(0)]

    async def test_who_is_above_us_or_can_be_is_not_a_child(self, h: Harness):
        await h.offer('trying', 'parent')
        assert (await h.child('trying')).closed.done()
        await h.say(await h.connected('parent'), LEVEL(0), SEARCH)

        assert (await h.child('parent')).closed.done()
        assert (await h.child(ME)).closed.done()
        assert h.distributed.children == ()

    async def test_a_child_is_not_tried_as_parent(self, h: Harness):
        await h.child('alice')
        await h.offer('alice')

        assert h.connector.calls == []

    async def test_what_a_child_says_about_its_place_is_nothing_to_us(self, h: Harness):
        child = await h.child()
        h.told()

        await h.say(child, LEVEL(0), ROOT('child'))

        assert h.distributed.parent is None
        assert h.told() == []

    async def test_the_depth_goes_up(self, h: Harness):
        child = await h.child()
        h.told()
        await h.say(child, m.DistributedChildDepth.Request(1))
        assert h.told() == [m.ChildDepth.Request(2)]

        parent = await h.parent()
        h.told()
        await h.say(child, m.DistributedChildDepth.Request(2**32 - 1))
        assert parent.sent == [m.DistributedChildDepth.Request(2**32 - 1)]
        assert h.told() == []


class TestDepth:
    """The deepest child counts, whichever said something last"""

    async def test_the_deepest_child_counts(self, h: Harness):
        deep, shallow = await h.child('deep'), await h.child('shallow')
        h.told()

        await h.say(deep, DEPTH(3))
        await h.say(shallow, DEPTH(0))

        assert h.told() == [m.ChildDepth.Request(4), m.ChildDepth.Request(4)]

    async def test_a_child_that_leaves_does_not_count(self, h: Harness):
        deep, shallow, silent = await h.child('deep'), await h.child('shallow'), await h.child('silent')
        await h.say(deep, DEPTH(3))
        await h.say(shallow, DEPTH(0))
        parent = await h.parent()
        h.told()

        await h.say(silent, None)
        assert parent.sent == []

        await h.say(deep, None)
        await h.say(shallow, None)
        assert parent.sent == [DEPTH(1), DEPTH(0)]
        assert h.told() == []

    async def test_a_reset_tells_it_once_and_not_to_the_parent_that_is_left(self, h: Harness):
        for depth, name in enumerate(('a', 'b', 'c')):
            await h.say(await h.child(name), DEPTH(depth))

        parent = await h.parent()
        parent.take()
        h.told()

        await h.wire.receive(m.ResetDistributed.Response())
        await let_the_loop_run()

        assert parent.sent == []
        assert h.told() == [*place(0, ME, True), m.ChildDepth.Request(0)]

    async def test_closing_says_nothing(self, h: Harness):
        await h.say(await h.child(), DEPTH(1))
        parent = await h.parent()
        parent.take()
        h.told()

        await h.distributed.close()

        assert parent.sent == []
        assert h.told() == []


class TestAcceptingChildren:
    """The server is told when we have the maximum of children, and when we
    accept more again
    """

    async def full(self, h: Harness) -> list[Peer]:
        h.distributed.speed_changed(ME, 2 * 5 * 1024)
        children = [await h.child('a')]
        assert h.told()[-1] == ACCEPT(True)
        children.append(await h.child('b'))
        return children

    async def test_it_is_told_when_that_changes(self, h: Harness):
        first, second = await self.full(h)
        assert h.told() == [ACCEPT(False)]

        await h.say(first, None)
        assert h.told() == [ACCEPT(True)]

        await h.say(second, None)
        assert h.told() == []

    async def test_a_second_connection_of_a_child_does_not_count(self, h: Harness):
        h.distributed.speed_changed(ME, 2 * 5 * 1024)
        h.told()

        unused = await h.child('a')
        await h.child('a')
        await h.say(unused, None)

        assert h.told() == []

    async def test_a_lower_maximum_keeps_the_children(self, h: Harness):
        await h.child('a')
        await h.child('b')
        h.told()

        h.distributed.speed_changed(ME, 2 * 5 * 1024)

        assert h.told() == [ACCEPT(False)]
        assert h.distributed.children == ('a', 'b')

    async def test_the_next_session_is_told_as_well(self, h: Harness):
        first, _ = await self.full(h)
        h.told()

        h.distributed.session_ended()
        h.distributed.session_started(INFO)
        assert h.told() == [*place(0, ME, True), ACCEPT(False)]

        # A child that leaves between the sessions is not told, the next one
        # starts with a server that thinks that we accept children
        h.distributed.session_ended()
        await h.say(first, None)
        h.distributed.session_started(INFO)
        assert h.told() == place(0, ME, True)

    async def test_after_a_reset_we_accept_children(self, h: Harness):
        await self.full(h)
        h.told()

        await h.wire.receive(m.ResetDistributed.Response())
        await let_the_loop_run()

        assert h.told() == [ACCEPT(True)]

    async def test_closing_says_nothing(self, h: Harness):
        await self.full(h)
        h.told()

        await h.distributed.close()

        assert h.told() == []


class TestSpeed:
    async def test_our_speed_is_asked_once_both_values_are_there(self, h: Harness):
        h.told()
        await h.wire.receive(m.ParentMinSpeed.Response(1))
        assert h.told() == []

        await h.wire.receive(m.ParentSpeedRatio.Response(50))
        assert h.told() == [m.GetUserStats.Request(ME)]

    @pytest.mark.parametrize(
        ('speed', 'children'),
        [(0, 0), (10 * 1024 - 1, 0), (10 * 1024, 5), (100 * 1024, 50), (2**32 - 1, module.MAX_CHILDREN)],
    )
    async def test_the_children_that_the_values_allow(self, h: Harness, speed: int, children: int):
        await h.wire.receive(m.ParentMinSpeed.Response(10))
        await h.wire.receive(m.ParentSpeedRatio.Response(20))
        h.told()

        h.distributed.speed_changed(ME, speed)

        assert h.distributed.max_children == children
        assert h.told() == [m.AcceptChildren.Request(children > 0)]

    async def test_a_speed_that_leaves_no_child_is_told_as_such(self, h: Harness):
        h.told()
        h.distributed.speed_changed(ME, 2 * 1024)

        assert h.distributed.max_children == 0
        assert h.told() == [m.AcceptChildren.Request(False)]

    async def test_a_ratio_of_nothing_is_not_used(self, h: Harness):
        await h.wire.receive(m.ParentSpeedRatio.Response(0))
        h.distributed.speed_changed(ME, 5 * 1024)

        assert h.distributed.max_children == 1

    async def test_the_speed_of_others_is_nothing_to_us(self, h: Harness):
        h.told()
        h.distributed.speed_changed('alice', FAST)

        assert h.told() == []
        assert h.distributed.max_children == module.DEFAULT_MAX_CHILDREN


class TestSnapshot:
    """What an application sees"""

    async def test_there_is_no_place_before_the_first_session(self, clock: ManualClock, scope: TaskScope):
        assert Harness(clock, scope).distributed.snapshot() == DistributedSnapshot(None, (), 0, None, None)

    async def test_without_a_parent_we_are_the_root(self, h: Harness):
        await h.child()

        expected = DistributedSnapshot(None, ('child',), module.DEFAULT_MAX_CHILDREN, ME, 0)
        assert h.distributed.snapshot() == expected

    async def test_with_a_parent_we_are_below_it(self, h: Harness):
        before = h.distributed.snapshot()
        await h.parent('alice', level=2, root='bob')
        h.distributed.speed_changed(ME, FAST)

        assert h.distributed.snapshot() == DistributedSnapshot('alice', (), 100, 'bob', 3)
        assert before == DistributedSnapshot(None, (), module.DEFAULT_MAX_CHILDREN, ME, 0)

    async def test_a_parent_that_is_lost(self, h: Harness):
        parent = await h.parent()
        parent.abort()
        await let_the_loop_run()

        assert h.distributed.snapshot() == DistributedSnapshot(None, (), module.DEFAULT_MAX_CHILDREN, ME, 0)

    async def test_the_place_stays_without_the_server(self, h: Harness):
        await h.parent()
        await h.child()
        before = h.distributed.snapshot()

        h.distributed.session_ended()

        assert h.distributed.snapshot() == before
        assert (before.parent, before.children) == ('parent', ('child',))

    async def test_nothing_is_left_after_closing(self, h: Harness):
        await h.parent()
        await h.child()

        await h.distributed.close()

        assert h.distributed.snapshot() == DistributedSnapshot()


class TestSearches:
    async def test_a_search_of_the_server_goes_to_the_children_and_then_to_us(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ):
        child = await h.child()
        child.take()
        monkeypatch.setattr(child, 'send_nowait', h.log.append)

        await h.wire.receive(embedded(SEARCH))

        assert h.log == [SEARCH.serialize(), IncomingSearch('searcher', 7, 'some song', SearchSource.SERVER)]

    async def test_our_own_search_is_passed_on(self, h: Harness):
        child = await h.child()
        child.take()

        await h.wire.receive(embedded(m.DistributedSearchRequest.Request(0x31, ME, 7, 'some song')))

        assert child.sent == [m.DistributedSearchRequest.Request(0x31, ME, 7, 'some song')]

    @pytest.mark.parametrize(
        'message', [SEARCH, m.DistributedServerSearchRequest.Request(3, 0x31, 'searcher', 7, 'some song')]
    )
    async def test_a_search_of_the_parent_goes_to_every_child(self, h: Harness, message: object):
        parent = await h.parent()
        children = [await h.child(name) for name in ('a', 'b')]
        for child in children:
            child.take()

        await h.say(parent, message)

        assert [child.sent for child in children] == [[SEARCH], [SEARCH]]
        assert h.log == [IncomingSearch('searcher', 7, 'some song', SearchSource.DISTRIBUTED)]

    @pytest.mark.parametrize(
        'contents',
        [
            SEARCH.serialize()[4:],
            pytest.param(bytes.fromhex('0331000000040000007573e9720100000001000000e9'), id='not UTF-8'),
            pytest.param(SEARCH.serialize()[4:] + b'\xff\xff', id='more than expected'),
        ],
    )
    @pytest.mark.parametrize('source', ['server', 'parent', 'older parent'])
    async def test_a_search_is_passed_on_as_it_was_received(self, h: Harness, contents: bytes, source: str):
        parent = await h.parent()
        child = await h.child()

        if source == 'server':
            await h.wire.receive(m.EmbeddedDistributedMessage.Response(contents))

        elif source == 'parent':
            await h.say(parent, framed(contents))

        else:
            await h.say(parent, framed(b'\x5d\0\0\0' + contents))

        assert child.frames_sent == [framed(contents)]
        assert len(h.log) == 1

    @pytest.mark.parametrize(
        'contents',
        [
            pytest.param(b'\xfe\x01\x02', id='unknown'),
            pytest.param(b'\x03\x31', id='incomplete'),
            pytest.param(LEVEL(3).serialize()[4:], id='not a search'),
        ],
    )
    async def test_something_else_of_the_server_is_only_passed_on(
        self, h: Harness, contents: bytes, monkeypatch: pytest.MonkeyPatch
    ):
        """It is for the children, not for us"""
        child = await h.child()
        sent: list[object] = []
        monkeypatch.setattr(child, 'send_nowait', sent.append)

        await h.wire.receive(m.EmbeddedDistributedMessage.Response(contents))

        assert sent == [framed(contents)]
        assert h.log == []
        assert h.distributed.position == Position(ME, 0)

    async def test_an_embedded_message_without_contents_is_ignored(self, h: Harness):
        child = await h.child()
        child.take()

        await h.wire.receive(m.EmbeddedDistributedMessage.Response(b''))

        assert child.sent == []
        assert h.log == []

    async def test_something_else_of_an_older_parent_is_ignored(self, h: Harness):
        parent, child = await h.parent(), await h.child()
        child.take()

        await h.say(parent, m.DistributedServerSearchRequest.Request(4, 0x31, 'searcher', 7, 'some song'))

        assert child.sent == []
        assert h.log == []

    @pytest.mark.parametrize('packed', [False, True])
    @pytest.mark.parametrize('contents', APPLICATION_MESSAGES)
    async def test_something_else_of_the_parent_is_only_passed_on(
        self, h: Harness, clock: ManualClock, contents: bytes, packed: bool
    ):
        parent, child = await h.parent(), await h.child()
        child.take()
        frame = framed(b'\x5d\0\0\0' + contents if packed else contents)

        await clock.advance(PARENT_SEARCH_TIMEOUT - 1)
        await h.say(parent, frame)

        assert child.frames_sent == [framed(contents)]
        assert h.log == []

        # It does not count as a search
        await clock.advance(1)
        assert h.distributed.parent is None
        assert parent.closed.result() is CloseReason.TIMEOUT

    @pytest.mark.parametrize('packed', [False, True])
    @pytest.mark.parametrize('contents', APPLICATION_MESSAGES)
    async def test_something_else_of_a_candidate_does_not_make_a_parent(
        self, h: Harness, contents: bytes, packed: bool
    ):
        child = await h.child()
        await h.offer('alice')
        alice = await h.connected('alice')
        frame = framed(b'\x5d\0\0\0' + contents if packed else contents)

        await h.say(alice, frame)
        assert child.frames_sent == []

        # From here on a search would make it the parent
        await h.say(alice, LEVEL(0), frame)

        assert child.frames_sent == [framed(contents)]
        assert h.distributed.parent is None
        assert not alice.closed.done()
        assert h.log == []

    async def test_something_else_of_a_child_is_ignored(self, h: Harness):
        child, other = await h.child('a'), await h.child('b')

        await h.say(child, LEVEL(1), ROOT('root'), framed(b'\x03\x30\0\0\0'))

        assert child.frames_sent == other.frames_sent == []

    @pytest.mark.parametrize('contents', APPLICATION_MESSAGES)
    async def test_something_else_of_the_server_is_passed_on_once(
        self, h: Harness, clock: ManualClock, contents: bytes
    ):
        parent, child = await h.parent(), await h.child()

        await clock.advance(PARENT_SEARCH_TIMEOUT - 1)
        await h.wire.receive(m.EmbeddedDistributedMessage.Response(contents))

        assert child.frames_sent == [framed(contents)]
        assert h.log == []

        await clock.advance(1)
        assert parent.closed.result() is CloseReason.TIMEOUT

    async def test_only_the_parent_gives_searches(self, h: Harness):
        child, other = await h.child('a'), await h.child('b')
        await h.offer('alice')
        candidate = await h.connected('alice')
        other.take()

        await h.say(child, SEARCH)
        await h.say(candidate, SEARCH)

        assert other.sent == []
        assert h.log == []

    @pytest.mark.parametrize('size', [module.MAX_SEARCH_SIZE, 2 * 1024 * 1024])
    async def test_a_search_that_is_too_large_is_not_passed_on(self, h: Harness, size: int):
        child = await h.child()
        child.take()

        # Two bytes per character
        await h.wire.receive(embedded(m.DistributedSearchRequest.Request(0x31, 'searcher', 7, '\xe9' * (size // 2))))

        assert child.sent == []
        assert not child.closed.done()
        assert len(h.log) == 1

    async def test_a_child_that_does_not_read_is_dropped(self, h: Harness):
        slow, other = await h.child('slow'), await h.child('other')
        slow.overloaded = True
        other.take()

        await h.wire.receive(embedded(SEARCH))

        assert slow.closed.result() is CloseReason.OVERLOADED
        assert other.sent == [SEARCH]
        assert h.distributed.children == ('other',)
        assert len(h.log) == 1

    async def test_what_waits_for_a_real_child_that_does_not_read_is_limited(self, h: Harness, clock: ManualClock):
        decoder = Decoder()
        limit = 64 * 1024
        async with socket_pair() as (ours, theirs):
            theirs.writer.transport.pause_reading()  # type: ignore[attr-defined]
            connection = MessageConnection(
                ours.reader,
                ours.writer,
                Channel.DISTRIBUTED,
                decoder=decoder,
                clock=clock,
                username='slow',
                high_water=limit,
            )
            h.distributed.accept(IncomingPeer('slow', PeerKind.DISTRIBUTED, connection, 1, indirect=False))
            await let_the_loop_run()
            search = embedded(m.DistributedSearchRequest.Request(0x31, 'searcher', 7, 'x' * 4000))
            waited = 0
            for _ in range(10_000):
                await h.wire.receive(search)
                if not h.distributed.children:
                    break

                waited = max(waited, connection.buffered)

            assert h.distributed.children == ()
            assert waited < limit + 5000
            assert connection.close_reason is CloseReason.OVERLOADED
            await eventually(lambda: len(h.distributed) == 0)

        await decoder.close()


class TestSession:
    async def test_the_parent_and_the_children_stay_when_the_session_ends(self, h: Harness):
        parent, child = await h.parent(), await h.child()
        await h.wire.receive(m.ParentMinSpeed.Response(1))
        h.told()
        child.take()

        h.distributed.session_ended()

        assert h.distributed.parameters == ParentParameters()
        await h.say(parent, SEARCH)
        assert child.sent == [SEARCH]
        assert h.told() == []

        h.distributed.session_started(INFO)
        assert h.told() == place(2, 'root', False)

    async def test_the_users_that_are_tried_do_not_stay(self, h: Harness):
        await h.offer('alice', 'bob')
        alice = await h.connected('alice')

        h.distributed.session_ended()
        await let_the_loop_run()

        assert alice.closed.done()
        assert h.connector.peers['bob'].cancelled()
        assert len(h.distributed) == 0

    async def test_a_parent_that_is_lost_without_a_session_is_told_in_the_next(self, h: Harness):
        parent = await h.parent()
        h.distributed.session_ended()
        h.told()

        await h.say(parent, None)
        assert h.told() == []

        h.distributed.session_started(INFO)
        assert h.told() == place(0, ME, True)

    async def test_the_children_hear_our_new_name(self, h: Harness):
        child = await h.child()
        child.take()
        h.distributed.session_ended()

        h.distributed.session_started(SessionInfo('other', *_rest(INFO)))

        assert child.sent == [ROOT('other')]

    async def test_a_reset_leaves_nobody(self, h: Harness):
        parent, child = await h.parent(), await h.child()
        h.told()

        await h.wire.receive(m.ResetDistributed.Response())
        await let_the_loop_run()

        assert parent.closed.done()
        assert child.closed.done()
        assert len(h.distributed) == 0
        assert h.told() == place(0, ME, True)

    async def test_a_reset_ends_the_search_for_a_parent(self, h: Harness):
        await h.offer('alice', 'bob')
        alice = await h.connected('alice')
        before = h.connector.peers['bob']

        # At once after each other, as when they come in one packet
        await h.wire.receive(m.ResetDistributed.Response())
        await h.offer('bob')

        assert alice.closed.done()
        assert before.cancelled()
        assert h.distributed.parent is None
        await h.say(await h.connected('bob'), LEVEL(0), SEARCH)
        assert h.distributed.parent == 'bob'

    async def test_the_values_of_the_server_are_kept(self, h: Harness):
        await h.wire.receive(m.ParentMinSpeed.Response(1))
        await h.wire.receive(m.ParentSpeedRatio.Response(2))
        await h.wire.receive(m.MinParentsInCache.Response(3))
        await h.wire.receive(m.ParentInactivityTimeout.Response(4))
        await h.wire.receive(m.DistributedAliveInterval.Response(5))

        assert h.distributed.parameters == ParentParameters(1, 2, 3, 4, 5)


class TestClose:
    async def test_closing_ends_everything(self, h: Harness):
        parent, child = await h.parent(), await h.child()
        h.told()

        await h.distributed.close()
        await let_the_loop_run()

        assert parent.closed.done()
        assert child.closed.done()
        assert len(h.distributed) == 0
        assert h.told() == []

    async def test_closing_ends_the_search_for_a_parent(self, h: Harness):
        await h.offer('alice', 'bob')
        alice = await h.connected('alice')

        await _in_time(h.distributed.close())
        await let_the_loop_run()

        assert alice.closed.done()
        assert h.connector.peers['bob'].cancelled()
        assert len(h.distributed) == 0

    async def test_nothing_is_taken_after_closing(self, h: Harness):
        await h.distributed.close()

        assert (await h.child()).closed.done()
        await h.offer('alice')
        assert h.connector.calls == []


def _rest(info: SessionInfo) -> list[object]:
    return [getattr(info, name) for name in SessionInfo.__slots__ if name != 'username']


async def _in_time(awaitable: Awaitable[object]) -> None:
    async with asyncio.timeout(5):
        await awaitable
