"""Rooms"""

import asyncio

import pytest

from aioslsk._core.rooms import Rooms
from aioslsk._core.users.registry import FollowReason
from aioslsk._model.config import RoomsConfig, UsersConfig
from aioslsk._model.enums import BlockFlag, RoomLeftReason, RoomRole, UserStatus
from aioslsk._model.errors import NotConnectedError, RequestTimeoutError, RoomJoinError
from aioslsk._model.events import (
    PublicChatMessageReceived,
    RoomJoined,
    RoomLeft,
    RoomListUpdated,
    RoomMembershipChanged,
    RoomMessageReceived,
    RoomOperatorChanged,
    RoomTickerChanged,
    RoomUserJoined,
    RoomUserLeft,
)
from aioslsk._model.rooms import RoomList, RoomMember, RoomSnapshot
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.primitives import RoomTicker, UserStats
from tests.unit.core.users.helpers import INFO, Harness
from tests.waiting import let_the_loop_run

STATS = UserStats(avg_speed=1000, uploads=5, shared_file_count=20, shared_folder_count=2)


def joined(room: str = 'lounge', users: tuple[str, ...] = ('me', 'alice'), **extra) -> m.JoinRoom.Response:
    count = len(users)
    return m.JoinRoom.Response(
        room,
        list(users),
        [UserStatus.ONLINE.value] * count,
        [STATS] * count,
        [3] * count,
        ['NL'] * count,
        **extra,
    )


class World:
    def __init__(self, scope: TaskScope, clock: ManualClock, rooms: RoomsConfig | None = None) -> None:
        self.h = Harness(scope, clock)
        self.config = rooms if rooms is not None else RoomsConfig()
        self.users_config = UsersConfig()
        self.rooms = Rooms(
            self.h.link,
            self.h.requests,
            self.h.users,
            ConfigView(lambda: self.config),
            ConfigView(lambda: self.users_config),
            self.h.events.append,
            scope,
            clock,
        )
        self.rooms.register_handlers(self.h.router)
        self.scope = scope

    @property
    def sent(self) -> list[object]:
        return self.h.link.sent

    def events(self, kind: type) -> list:
        return [event for event in self.h.events if isinstance(event, kind)]

    async def start(self) -> None:
        self.h.users.session_started(INFO)
        self.rooms.session_started(INFO)
        await let_the_loop_run()

    async def join(self, room: str = 'lounge', response: m.JoinRoom.Response | None = None) -> None:
        task = self.scope.spawn(self.rooms.join(room), name=f'join-{room}')
        await let_the_loop_run()
        await self.h.receive(response if response is not None else joined(room))
        await task

    def clear(self) -> None:
        self.h.link.sent.clear()
        self.h.events.clear()


@pytest.fixture
async def w(scope: TaskScope, clock: ManualClock) -> World:
    world = World(scope, clock)
    await world.start()
    world.clear()
    return world


async def outcome(coro) -> object:
    try:
        return await coro

    except Exception as exc:
        return exc


class TestJoining:
    async def test_the_room_is_joined_when_the_server_says_so(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.join('lounge'), name='join')
        await let_the_loop_run()
        assert w.sent == [m.JoinRoom.Request('lounge', False)]
        assert not task.done()

        await w.h.receive(joined())
        snapshot = await task

        assert snapshot.name == 'lounge'
        assert snapshot.joined
        assert snapshot.user_count == 2
        assert snapshot.members == {'me': RoomMember('NL', 3), 'alice': RoomMember('NL', 3)}
        assert w.events(RoomJoined) == [RoomJoined('lounge')]

    async def test_the_members_are_followed_users_with_their_data(self, w: World):
        await w.join()

        alice = w.h.users.snapshot('alice')
        assert alice is not None
        assert alice.status is UserStatus.ONLINE
        assert alice.stats is not None and alice.stats.uploads == 5
        assert [snapshot.name for snapshot in w.rooms.members('lounge')] == ['me', 'alice']
        # the server tells about them by itself
        assert not [message for message in w.sent if isinstance(message, m.AddUser.Request)]

    async def test_the_room_is_joined_as_private_when_asked(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.join('secret', True), name='join')
        await let_the_loop_run()
        assert w.sent == [m.JoinRoom.Request('secret', True)]

        await w.h.receive(joined('secret', owner='me', operators=['bob']))
        snapshot = await task

        assert snapshot.private
        assert snapshot.owner == 'me'
        assert snapshot.operators == {'bob'}
        assert snapshot.role is RoomRole.OWNER

    async def test_a_refusal_fails_the_join(self, w: World, scope: TaskScope):
        task = scope.spawn(outcome(w.rooms.join('secret')), name='join')
        await let_the_loop_run()

        await w.h.receive(m.CannotCreateRoom.Response('secret'))

        error = await task
        assert isinstance(error, RoomJoinError)
        assert error.room == 'secret'
        assert w.rooms.get('secret') is None

    async def test_no_answer_is_a_timeout(self, w: World, scope: TaskScope, clock: ManualClock):
        task = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()

        await clock.advance(10)

        assert isinstance(await task, RequestTimeoutError)

    async def test_a_joined_room_is_not_joined_again(self, w: World):
        await w.join()
        w.clear()

        snapshot = await w.rooms.join('lounge')

        assert snapshot.joined
        assert w.sent == []

    async def test_callers_share_the_join(self, w: World, scope: TaskScope):
        first = scope.spawn(w.rooms.join('lounge'), name='first')
        second = scope.spawn(w.rooms.join('lounge'), name='second')
        await let_the_loop_run()

        await w.h.receive(joined())

        assert await first == await second
        assert w.sent == [m.JoinRoom.Request('lounge', False)]

    async def test_a_join_of_other_privacy_is_refused_while_one_is_in_progress(self, w: World, scope: TaskScope):
        first = scope.spawn(w.rooms.join('secret', False), name='first')
        await let_the_loop_run()

        with pytest.raises(RoomJoinError, match="joined as public"):
            await w.rooms.join('secret', True)

        assert w.sent == [m.JoinRoom.Request('secret', False)]
        await w.h.receive(joined('secret'))
        assert not (await first).private

    async def test_a_public_join_is_refused_while_a_private_one_is_in_progress(self, w: World, scope: TaskScope):
        first = scope.spawn(w.rooms.join('secret', True), name='first')
        await let_the_loop_run()

        with pytest.raises(RoomJoinError, match="joined as private"):
            await w.rooms.join('secret', False)

        assert w.sent == [m.JoinRoom.Request('secret', True)]
        await w.h.receive(joined('secret', owner='me', operators=[]))
        assert (await first).private

    async def test_the_privacy_counts_again_when_the_join_is_done(self, w: World, scope: TaskScope):
        task = scope.spawn(outcome(w.rooms.join('secret', False)), name='first')
        await let_the_loop_run()
        await w.h.receive(m.CannotCreateRoom.Response('secret'))
        assert isinstance(await task, RoomJoinError)

        task = scope.spawn(w.rooms.join('secret', True), name='second')
        await let_the_loop_run()

        assert w.sent[-1] == m.JoinRoom.Request('secret', True)
        await w.h.receive(joined('secret', owner='me', operators=[]))
        assert (await task).private

    async def test_a_room_that_exists_is_joined_as_it_is(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.join('lounge', True), name='join')
        await let_the_loop_run()

        await w.h.receive(joined('lounge'))

        snapshot = await task
        assert w.sent == [m.JoinRoom.Request('lounge', True)]
        assert snapshot.joined and not snapshot.private

    async def test_a_late_reply_still_joins_the_room(self, w: World, scope: TaskScope, clock: ManualClock):
        task = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        await clock.advance(10)
        await task

        await w.h.receive(joined())

        assert w.rooms.get('lounge').joined  # type: ignore[union-attr]
        assert w.events(RoomJoined) == [RoomJoined('lounge')]

    async def test_the_tickers_come_after_the_join(self, w: World):
        await w.join()

        await w.h.receive(m.RoomTickers.Response('lounge', [RoomTicker('alice', 'hi')]))

        assert w.rooms.get('lounge').tickers == {'alice': 'hi'}  # type: ignore[union-attr]
        assert w.events(RoomTickerChanged) == []  # part of the join

    async def test_the_joined_rooms_are_listed_in_the_order_they_were_joined(self, w: World):
        await w.join('b')
        await w.join('a')

        assert [room.name for room in w.rooms.joined] == ['b', 'a']


class TestLeaving:
    async def test_the_server_confirms(self, w: World, scope: TaskScope):
        await w.join()
        w.clear()

        task = scope.spawn(w.rooms.leave('lounge'), name='leave')
        await let_the_loop_run()
        assert w.sent == [m.LeaveRoom.Request('lounge')]
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await task

        assert w.events(RoomLeft) == [RoomLeft('lounge', RoomLeftReason.REQUESTED)]
        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]
        assert w.rooms.joined == []
        assert not w.h.users.is_followed('alice')

    async def test_leaving_a_room_that_is_not_joined_does_nothing(self, w: World):
        await w.rooms.leave('lounge')

        assert w.sent == []

    async def test_a_room_that_was_left_is_not_joined_again(self, w: World, scope: TaskScope):
        await w.join()
        task = scope.spawn(w.rooms.leave('lounge'), name='leave')
        await let_the_loop_run()
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await task

        w.rooms.session_ended()
        w.h.users.session_ended()
        w.clear()
        w.h.users.session_started(INFO)
        w.rooms.session_started(INFO)
        await let_the_loop_run()

        assert w.sent == [m.AddUser.Request('me')]

    async def test_the_server_can_remove_us(self, w: World):
        await w.join()

        await w.h.receive(m.LeaveRoom.Response('lounge'))

        assert w.events(RoomLeft) == [RoomLeft('lounge', RoomLeftReason.REQUESTED)]


class TestLeavingWhileJoining:
    async def next_session(self, w: World) -> None:
        w.rooms.session_ended()
        w.h.users.session_ended()
        w.clear()
        w.h.users.session_started(INFO)
        w.rooms.session_started(INFO)
        await let_the_loop_run()

    async def test_a_leave_waits_for_the_join_and_then_leaves(self, w: World, scope: TaskScope):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        assert w.sent == [m.JoinRoom.Request('lounge', False)]

        await w.h.receive(joined())
        await let_the_loop_run()
        assert w.sent == [m.JoinRoom.Request('lounge', False), m.LeaveRoom.Request('lounge')]
        assert not leaving.done()
        await w.h.receive(m.LeaveRoom.Response('lounge'))

        assert not isinstance(await joining, Exception)
        assert await leaving is None
        assert w.rooms.joined == []
        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]
        assert not w.h.users.is_followed('alice')
        assert w.events(RoomLeft) == [RoomLeft('lounge', RoomLeftReason.REQUESTED)]

    async def test_a_room_that_was_left_during_its_join_is_not_joined_again(self, w: World, scope: TaskScope):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        await w.h.receive(joined())
        await let_the_loop_run()
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await joining
        await leaving

        await self.next_session(w)

        assert w.sent == [m.AddUser.Request('me')]

    async def test_the_leave_of_a_refused_join_sends_nothing(self, w: World, scope: TaskScope):
        joining = scope.spawn(outcome(w.rooms.join('secret')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('secret')), name='leave')
        await let_the_loop_run()

        await w.h.receive(m.CannotCreateRoom.Response('secret'))

        assert isinstance(await joining, RoomJoinError)
        assert await leaving is None
        assert w.sent == [m.JoinRoom.Request('secret', False)]

    async def test_a_join_that_got_no_answer_is_left_in_order(self, w: World, scope: TaskScope, clock: ManualClock):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()

        await clock.advance(10)

        assert isinstance(await joining, RequestTimeoutError)
        assert w.sent == [m.JoinRoom.Request('lounge', False), m.LeaveRoom.Request('lounge')]
        # The server answers both, in the order it got them
        await w.h.receive(joined())
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        assert await leaving is None
        assert w.rooms.joined == []
        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]

    async def test_a_join_after_the_late_answer_waits_for_the_leave(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        await clock.advance(10)
        assert isinstance(await joining, RequestTimeoutError)
        await w.h.receive(joined())  # the late answer to the first join

        again = scope.spawn(outcome(w.rooms.join('lounge')), name='join again')
        await let_the_loop_run()
        assert not again.done()  # not the room as the late answer left it
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 1

        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await let_the_loop_run()
        assert await leaving is None
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 2
        await w.h.receive(joined())

        assert isinstance(await again, RoomSnapshot)
        assert w.rooms.get('lounge').joined  # type: ignore[union-attr]

    async def test_a_leave_that_is_not_answered_makes_the_next_join_ask_again(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        await clock.advance(10)
        assert isinstance(await joining, RequestTimeoutError)
        await w.h.receive(joined())

        await clock.advance(10)  # nobody answers the leave either

        assert isinstance(await leaving, RequestTimeoutError)
        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]
        again = scope.spawn(outcome(w.rooms.join('lounge')), name='join again')
        await let_the_loop_run()
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 2
        await w.h.receive(joined())
        assert isinstance(await again, RoomSnapshot)

    async def test_a_reconnect_between_the_replies_leaves_nothing_to_wait_for(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        await clock.advance(10)
        assert isinstance(await joining, RequestTimeoutError)

        w.h.requests.fail_server(w.h.requests.generation, ConnectionLost(CloseReason.EOF))

        assert isinstance(await leaving, NotConnectedError)
        await self.next_session(w)
        again = scope.spawn(outcome(w.rooms.join('lounge')), name='join again')
        await let_the_loop_run()
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 1
        await w.h.receive(joined())
        assert isinstance(await again, RoomSnapshot)

    async def test_a_join_that_is_lost_with_the_connection_needs_no_leave(self, w: World, scope: TaskScope):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()

        w.h.requests.fail_server(w.h.requests.generation, ConnectionLost(CloseReason.EOF))

        assert isinstance(await joining, NotConnectedError)
        assert await leaving is None
        assert w.sent == [m.JoinRoom.Request('lounge', False)]
        await self.next_session(w)
        assert w.sent == [m.AddUser.Request('me')]

    async def test_a_caller_that_is_cancelled_does_not_stop_the_leave(self, w: World, scope: TaskScope):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(w.rooms.leave('lounge'), name='leave')
        await let_the_loop_run()

        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving

        await w.h.receive(joined())
        await let_the_loop_run()
        assert m.LeaveRoom.Request('lounge') in w.sent
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await joining
        assert w.rooms.joined == []

    async def test_a_caller_that_leaves_twice_shares_the_leave(self, w: World, scope: TaskScope):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        first = scope.spawn(outcome(w.rooms.leave('lounge')), name='first')
        second = scope.spawn(outcome(w.rooms.leave('lounge')), name='second')
        await let_the_loop_run()
        await w.h.receive(joined())
        await let_the_loop_run()
        await w.h.receive(m.LeaveRoom.Response('lounge'))

        await joining
        assert await first is None
        assert await second is None
        assert w.sent.count(m.LeaveRoom.Request('lounge')) == 1

    async def test_a_room_of_the_settings_comes_back_with_the_next_session(self, scope: TaskScope, clock: ManualClock):
        w = World(scope, clock, RoomsConfig(auto_join=('lounge',)))
        await w.start()
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 1
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        await w.h.receive(joined())
        await let_the_loop_run()
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await joining
        await leaving

        await self.next_session(w)

        assert m.JoinRoom.Request('lounge', False) in w.sent


class TestIntent:
    """What we asked for is not what the server confirmed"""

    async def test_a_late_answer_after_a_leave_is_corrected_once(self, w: World, scope: TaskScope, clock: ManualClock):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        await clock.advance(10)
        assert isinstance(await joining, RequestTimeoutError)

        await w.rooms.leave('lounge')  # nothing is known of the room
        assert w.sent == [m.JoinRoom.Request('lounge', False)]
        await w.h.receive(joined())  # the answer to the join
        await let_the_loop_run()

        assert w.sent == [m.JoinRoom.Request('lounge', False), m.LeaveRoom.Request('lounge')]
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await let_the_loop_run()
        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]
        assert w.rooms.joined == []
        assert w.events(RoomLeft) == [RoomLeft('lounge', RoomLeftReason.REQUESTED)]
        assert w.sent.count(m.LeaveRoom.Request('lounge')) == 1

    async def test_a_late_answer_during_a_leave_is_not_corrected_twice(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        await clock.advance(10)
        await joining

        await w.h.receive(joined())
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await leaving

        assert w.sent.count(m.LeaveRoom.Request('lounge')) == 1

    async def test_the_correction_is_not_repeated_when_the_server_does_not_answer_it(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        await clock.advance(10)
        await joining
        await w.rooms.leave('lounge')
        await w.h.receive(joined())

        await clock.advance(600)
        await let_the_loop_run()

        assert w.sent.count(m.LeaveRoom.Request('lounge')) == 1

    async def test_an_answer_to_a_join_of_a_room_we_want_stays(self, w: World):
        await w.join()

        assert w.sent == [m.JoinRoom.Request('lounge', False)]
        assert [room.name for room in w.rooms.joined] == ['lounge']

    async def test_a_join_that_failed_with_the_connection_is_not_joined_again(self, w: World):
        w.h.link.fail = True
        with pytest.raises(NotConnectedError):
            await w.rooms.join('lounge')
        w.h.link.fail = False

        w.rooms.session_ended()
        w.h.users.session_ended()
        w.clear()
        w.h.users.session_started(INFO)
        w.rooms.session_started(INFO)
        await let_the_loop_run()

        assert m.JoinRoom.Request('lounge', False) not in w.sent

    async def test_the_order_of_the_joined_rooms_is_the_order_of_the_answers(self, w: World, scope: TaskScope):
        first = scope.spawn(w.rooms.join('a'), name='a')
        second = scope.spawn(w.rooms.join('b'), name='b')
        await let_the_loop_run()

        await w.h.receive(joined('b'))
        await w.h.receive(joined('a'))
        await first
        await second

        assert [room.name for room in w.rooms.joined] == ['b', 'a']

    async def timed_out_join(self, w: World, scope: TaskScope, clock: ManualClock) -> None:
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        await clock.advance(10)
        assert isinstance(await joining, RequestTimeoutError)

    async def test_a_join_during_the_correction_waits_for_it(self, w: World, scope: TaskScope, clock: ManualClock):
        await self.timed_out_join(w, scope, clock)
        await w.rooms.leave('lounge')
        await w.h.receive(joined())  # the late answer
        await let_the_loop_run()
        assert w.sent[-1] == m.LeaveRoom.Request('lounge')

        again = scope.spawn(outcome(w.rooms.join('lounge')), name='join again')
        await let_the_loop_run()
        assert not again.done()  # the room is not the one the answer made
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 1

        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await let_the_loop_run()
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 2
        await w.h.receive(joined())

        snapshot = await again
        assert isinstance(snapshot, RoomSnapshot) and snapshot.joined
        assert [room.name for room in w.rooms.joined] == ['lounge']

    async def test_a_correction_that_is_not_answered_makes_the_next_join_ask_again(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        await self.timed_out_join(w, scope, clock)
        await w.rooms.leave('lounge')
        await w.h.receive(joined())
        await let_the_loop_run()

        await clock.advance(10)  # nobody answers the leave
        await let_the_loop_run()

        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]
        again = scope.spawn(outcome(w.rooms.join('lounge')), name='join again')
        await let_the_loop_run()
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 2
        assert w.sent.count(m.LeaveRoom.Request('lounge')) == 1
        await w.h.receive(joined())
        assert isinstance(await again, RoomSnapshot)

    async def test_the_session_ending_during_the_correction_is_no_error(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        await self.timed_out_join(w, scope, clock)
        await w.rooms.leave('lounge')
        await w.h.receive(joined())
        await let_the_loop_run()

        w.rooms.session_ended()
        w.h.requests.fail_server(w.h.requests.generation, ConnectionLost(CloseReason.EOF))
        await let_the_loop_run()

        assert len(w.rooms._leaves) == 0
        assert w.rooms.joined == []

    async def test_the_late_answer_of_a_leave_does_not_undo_a_newer_join(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        await w.join()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        await clock.advance(10)
        assert isinstance(await leaving, RequestTimeoutError)
        again = scope.spawn(outcome(w.rooms.join('lounge')), name='join again')
        await let_the_loop_run()
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 2

        await w.h.receive(m.LeaveRoom.Response('lounge'))  # the late one
        await w.h.receive(joined())

        assert isinstance(await again, RoomSnapshot)
        assert [room.name for room in w.rooms.joined] == ['lounge']
        assert w.rooms._wanted == {'lounge': False}
        assert w.sent.count(m.LeaveRoom.Request('lounge')) == 1

    async def test_a_leave_that_is_not_answered_makes_the_next_join_ask_again(
        self, w: World, scope: TaskScope, clock: ManualClock
    ):
        await w.join()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()

        await clock.advance(10)

        assert isinstance(await leaving, RequestTimeoutError)
        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]
        again = scope.spawn(outcome(w.rooms.join('lounge')), name='join again')
        await let_the_loop_run()
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 2
        await w.h.receive(m.LeaveRoom.Response('lounge'))  # the late answer
        await w.h.receive(joined())
        assert (await again).joined  # type: ignore[union-attr]

    async def test_the_list_that_is_returned_is_the_answer_to_the_request(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.room_list(), name='list')
        await let_the_loop_run()

        await w.h.receive(m.RoomList.Response(['lounge'], [10], [], [], [], [], []))
        w.rooms.session_ended()

        assert (await task).public == {'lounge': 10}

    async def test_a_list_that_comes_later_is_not_the_answer(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.room_list(), name='list')
        await let_the_loop_run()

        await w.h.receive(m.RoomList.Response(['lounge'], [10], [], [], [], [], []))
        await w.h.receive(m.RoomList.Response(['jazz'], [3], [], [], [], [], []))

        assert (await task).public == {'lounge': 10}

    async def test_callers_that_share_the_request_get_the_same_list(self, w: World, scope: TaskScope):
        tasks = [scope.spawn(w.rooms.room_list(), name=f'list-{n}') for n in range(2)]
        await let_the_loop_run()
        assert w.sent == [m.RoomList.Request()]

        await w.h.receive(m.RoomList.Response(['lounge'], [4], [], [], [], [], []))

        first, second = [await task for task in tasks]
        assert first == second and first.public == {'lounge': 4}


class TestJoiningWhileLeaving:
    async def test_a_join_waits_for_the_leave(self, w: World, scope: TaskScope):
        await w.join()
        w.clear()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        joining = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()
        assert w.sent == [m.LeaveRoom.Request('lounge')]
        assert not joining.done()

        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await let_the_loop_run()
        assert w.sent == [m.LeaveRoom.Request('lounge'), m.JoinRoom.Request('lounge', False)]
        await w.h.receive(joined())

        assert await leaving is None
        snapshot = await joining
        assert not isinstance(snapshot, Exception)
        assert snapshot.joined  # type: ignore[union-attr]
        assert [room.name for room in w.rooms.joined] == ['lounge']

    async def test_a_join_after_a_leave_that_waits_for_a_join_comes_last(self, w: World, scope: TaskScope):
        first = scope.spawn(outcome(w.rooms.join('lounge')), name='first')
        await let_the_loop_run()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        second = scope.spawn(outcome(w.rooms.join('lounge')), name='second')
        await let_the_loop_run()

        await w.h.receive(joined())
        await let_the_loop_run()
        await w.h.receive(m.LeaveRoom.Response('lounge'))
        await let_the_loop_run()
        await w.h.receive(joined())

        await first
        assert await leaving is None
        assert not isinstance(await second, Exception)
        assert [room.name for room in w.rooms.joined] == ['lounge']
        assert w.sent.count(m.JoinRoom.Request('lounge', False)) == 2

    async def test_a_join_that_was_waiting_can_be_cancelled(self, w: World, scope: TaskScope):
        await w.join()
        leaving = scope.spawn(outcome(w.rooms.leave('lounge')), name='leave')
        await let_the_loop_run()
        joining = scope.spawn(w.rooms.join('lounge'), name='join')
        await let_the_loop_run()

        joining.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joining

        await w.h.receive(m.LeaveRoom.Response('lounge'))
        assert await leaving is None
        assert w.rooms.joined == []

    async def test_the_privacy_conflict_is_still_refused(self, w: World, scope: TaskScope):
        joining = scope.spawn(outcome(w.rooms.join('lounge', True)), name='join')
        await let_the_loop_run()

        with pytest.raises(RoomJoinError):
            await w.rooms.join('lounge', False)

        await w.h.receive(joined('lounge', owner='me'))
        await joining


class TestOthers:
    async def test_a_user_joins(self, w: World):
        await w.join()
        w.clear()

        await w.h.receive(m.UserJoinedRoom.Response('lounge', 'bob', UserStatus.AWAY.value, STATS, 2, 'BE'))

        assert w.rooms.get('lounge').members['bob'] == RoomMember('BE', 2)  # type: ignore[union-attr]
        assert w.h.users.snapshot('bob').status is UserStatus.AWAY  # type: ignore[union-attr]
        assert w.events(RoomUserJoined) == [RoomUserJoined('lounge', 'bob')]

    async def test_a_user_that_is_already_there_is_not_joined_again(self, w: World):
        await w.join()
        w.clear()

        await w.h.receive(m.UserJoinedRoom.Response('lounge', 'alice', UserStatus.ONLINE.value, STATS, 9, 'BE'))

        assert w.events(RoomUserJoined) == []
        assert w.rooms.get('lounge').members['alice'] == RoomMember('BE', 9)  # type: ignore[union-attr]

    async def test_a_user_leaves(self, w: World):
        await w.join()
        await w.h.receive(m.RoomTickers.Response('lounge', [RoomTicker('alice', 'hi')]))
        w.clear()

        await w.h.receive(m.UserLeftRoom.Response('lounge', 'alice'))

        room = w.rooms.get('lounge')
        assert room is not None and 'alice' not in room.members and 'alice' not in room.tickers
        assert not w.h.users.is_followed('alice')
        assert w.events(RoomUserLeft) == [RoomUserLeft('lounge', 'alice')]

    async def test_a_member_that_is_also_a_friend_stays_followed(self, w: World):
        w.h.users.follow('alice', FollowReason.FRIEND)
        await w.join()

        await w.h.receive(m.UserLeftRoom.Response('lounge', 'alice'))

        assert w.h.users.is_followed('alice')

    async def test_a_user_of_a_room_that_is_not_joined_is_ignored(self, w: World):
        await w.h.receive(m.UserJoinedRoom.Response('lounge', 'bob', 2, STATS, 2, 'BE'))

        assert w.h.events == []


class TestSaying:
    async def test_a_message_is_published(self, w: World, clock: ManualClock):
        await w.h.receive(m.RoomChatMessage.Response('lounge', 'alice', 'hello'))

        assert len(w.events(RoomMessageReceived)) == 1
        event = w.events(RoomMessageReceived)[0]
        assert (event.room, event.user, event.text) == ('lounge', 'alice', 'hello')
        assert event.timestamp.timestamp() == clock.time()

    async def test_a_blocked_user_is_dropped(self, w: World):
        w.users_config = UsersConfig(blocked={'alice': BlockFlag.ROOMS})

        await w.h.receive(m.RoomChatMessage.Response('lounge', 'alice', 'hello'))
        await w.h.receive(m.PublicChatMessage.Response('lounge', 'alice', 'hello'))

        assert w.h.events == []

    async def test_the_public_chat_is_published(self, w: World):
        await w.h.receive(m.PublicChatMessage.Response('lounge', 'alice', 'hello'))

        assert w.events(PublicChatMessageReceived) == [PublicChatMessageReceived('lounge', 'alice', 'hello')]

    async def test_saying_something_waits_for_the_echo(self, w: World, scope: TaskScope):
        await w.join()
        w.clear()

        task = scope.spawn(w.rooms.send_message('lounge', 'hi'), name='say')
        await let_the_loop_run()
        assert w.sent == [m.RoomChatMessage.Request('lounge', 'hi')]
        assert not task.done()

        await w.h.receive(m.RoomChatMessage.Response('lounge', 'me', 'hi'))
        await task

    async def test_the_message_of_another_member_is_not_our_echo(self, w: World, scope: TaskScope):
        await w.join()
        w.clear()
        task = scope.spawn(w.rooms.send_message('lounge', 'hi'), name='say')
        await let_the_loop_run()

        await w.h.receive(m.RoomChatMessage.Response('lounge', 'alice', 'hi'))
        await let_the_loop_run()

        assert not task.done()
        assert [event.user for event in w.events(RoomMessageReceived)] == ['alice']
        await w.h.receive(m.RoomChatMessage.Response('lounge', 'me', 'hi'))
        await task

    async def test_the_ticker_of_another_member_is_not_our_echo(self, w: World, scope: TaskScope):
        await w.join()
        w.clear()
        task = scope.spawn(w.rooms.set_ticker('lounge', 'busy'), name='ticker')
        await let_the_loop_run()

        await w.h.receive(m.RoomTickerAdded.Response('lounge', 'alice', 'busy'))
        await let_the_loop_run()

        assert not task.done()
        assert w.events(RoomTickerChanged) == [RoomTickerChanged('lounge', 'alice', 'busy')]
        await w.h.receive(m.RoomTickerAdded.Response('lounge', 'me', 'busy'))
        await task

    async def test_saying_something_in_a_room_that_is_not_joined_is_refused(self, w: World):
        with pytest.raises(ValueError):
            await w.rooms.send_message('lounge', 'hi')

    async def test_a_ticker_waits_for_the_echo(self, w: World, scope: TaskScope):
        await w.join()
        w.clear()

        task = scope.spawn(w.rooms.set_ticker('lounge', 'busy'), name='ticker')
        await let_the_loop_run()
        assert w.sent == [m.SetRoomTicker.Request('lounge', 'busy')]

        await w.h.receive(m.RoomTickerAdded.Response('lounge', 'me', 'busy'))
        await task

        assert w.rooms.get('lounge').tickers == {'me': 'busy'}  # type: ignore[union-attr]
        assert w.events(RoomTickerChanged) == [RoomTickerChanged('lounge', 'me', 'busy')]

    async def test_a_ticker_is_removed(self, w: World):
        await w.join()
        await w.h.receive(m.RoomTickerAdded.Response('lounge', 'alice', 'hi'))
        w.clear()

        await w.h.receive(m.RoomTickerRemoved.Response('lounge', 'alice'))

        assert w.events(RoomTickerChanged) == [RoomTickerChanged('lounge', 'alice', None)]

    async def test_an_empty_ticker_is_sent_without_waiting(self, w: World):
        await w.join()
        w.clear()

        await w.rooms.set_ticker('lounge', '')

        assert w.sent == [m.SetRoomTicker.Request('lounge', '')]


class TestDisconnect:
    async def test_every_joined_room_is_left_without_the_members_leaving(self, w: World):
        await w.join('a')
        await w.join('b', joined('b', ('me', 'bob')))
        w.clear()

        w.rooms.session_ended()

        assert w.events(RoomLeft) == [
            RoomLeft('a', RoomLeftReason.DISCONNECTED),
            RoomLeft('b', RoomLeftReason.DISCONNECTED),
        ]
        assert w.events(RoomUserLeft) == []
        assert w.rooms.joined == []
        assert w.rooms.get('a') is None

    async def test_the_members_are_no_longer_followed(self, w: World):
        await w.join()

        w.rooms.session_ended()

        assert not w.h.users.is_followed('alice')

    async def test_the_rooms_are_joined_again_with_the_next_session(self, w: World, scope: TaskScope):
        await w.join('a')
        await w.join('b')
        w.rooms.session_ended()
        w.h.users.session_ended()
        w.clear()

        w.h.users.session_started(INFO)
        w.rooms.session_started(INFO)
        await let_the_loop_run()

        assert [message for message in w.sent if isinstance(message, m.JoinRoom.Request)] == [
            m.JoinRoom.Request('a', False),
            m.JoinRoom.Request('b', False),
        ]
        await w.h.receive(joined('a'))
        await w.h.receive(joined('b'))
        await let_the_loop_run()
        assert w.events(RoomJoined) == [RoomJoined('a'), RoomJoined('b')]

    async def test_a_room_survives_a_session_that_ends_before_it_is_joined(self, w: World):
        await w.join('a')
        await w.join('b')
        await self.restart(w, interrupt=True)
        assert [message for message in w.sent if isinstance(message, m.JoinRoom.Request)] == [
            m.JoinRoom.Request('a', False),
            m.JoinRoom.Request('b', False),
        ]

        await self.restart(w, interrupt=False)

        assert [message for message in w.sent if isinstance(message, m.JoinRoom.Request)] == [
            m.JoinRoom.Request('a', False),
            m.JoinRoom.Request('b', False),
        ]
        await w.h.receive(joined('a'))
        await w.h.receive(joined('b'))
        await let_the_loop_run()
        assert [room.name for room in w.rooms.joined] == ['a', 'b']

    async def test_a_room_that_was_left_stays_left_across_sessions(self, w: World, scope: TaskScope):
        await w.join('a')
        await w.join('b')
        await self.restart(w, interrupt=True)
        await w.rooms.leave('a')

        await self.restart(w, interrupt=False)

        assert [message for message in w.sent if isinstance(message, m.JoinRoom.Request)] == [
            m.JoinRoom.Request('b', False)
        ]
        await w.h.receive(joined('b'))
        await let_the_loop_run()

    async def test_a_room_that_the_server_refuses_is_not_asked_again(self, w: World):
        await w.join('a')
        await self.restart(w, interrupt=False, answer=False)
        await w.h.receive(m.CannotCreateRoom.Response('a'))
        await let_the_loop_run()

        await self.restart(w, interrupt=False, answer=False)

        assert [message for message in w.sent if isinstance(message, m.JoinRoom.Request)] == []

    @staticmethod
    async def restart(w: World, *, interrupt: bool, answer: bool = True) -> None:
        """End the session and start the next, optionally ending that one
        before the rooms are joined
        """
        w.rooms.session_ended()
        w.h.users.session_ended()
        w.clear()
        w.h.users.session_started(INFO)
        w.rooms.session_started(INFO)
        await let_the_loop_run()
        if interrupt:
            w.h.requests.fail_server(w.h.requests.generation, ConnectionLost(CloseReason.EOF))
            await let_the_loop_run()

    async def test_only_the_auto_join_rooms_are_joined_when_rejoining_is_off(
        self, scope: TaskScope, clock: ManualClock
    ):
        w = World(scope, clock, RoomsConfig(auto_join=('a',), rejoin_on_reconnect=False))
        await w.start()
        await w.h.receive(joined('a'))
        await w.join('b')
        w.rooms.session_ended()
        w.h.users.session_ended()
        w.clear()

        w.h.users.session_started(INFO)
        w.rooms.session_started(INFO)
        await let_the_loop_run()

        assert [message for message in w.sent if isinstance(message, m.JoinRoom.Request)] == [
            m.JoinRoom.Request('a', False)
        ]
        await w.h.receive(joined('a'))
        await let_the_loop_run()


class TestAutoJoin:
    async def test_the_rooms_are_joined_when_the_session_starts(self, scope: TaskScope, clock: ManualClock):
        w = World(scope, clock, RoomsConfig(auto_join=('a', 'b')))

        await w.start()

        assert [message for message in w.sent if isinstance(message, m.JoinRoom.Request)] == [
            m.JoinRoom.Request('a', False),
            m.JoinRoom.Request('b', False),
        ]
        await w.h.receive(joined('a'))
        await w.h.receive(joined('b'))
        await let_the_loop_run()
        assert w.rooms.get('a').auto_join  # type: ignore[union-attr]

    async def test_an_empty_list_joins_nothing(self, w: World):
        assert not [message for message in w.sent if isinstance(message, m.JoinRoom.Request)]

    async def test_a_room_that_cannot_be_joined_is_logged(
        self, scope: TaskScope, clock: ManualClock, caplog: pytest.LogCaptureFixture
    ):
        w = World(scope, clock, RoomsConfig(auto_join=('a',)))
        await w.start()

        await w.h.receive(m.CannotCreateRoom.Response('a'))
        await let_the_loop_run()

        assert "failed to join room a" in caplog.text


class TestWithoutAConnection:
    async def test_a_join_fails_when_there_is_no_connection(self, w: World):
        before = len(w.h.requests)
        w.h.link.fail = True

        with pytest.raises(NotConnectedError) as raised:
            await w.rooms.join('lounge')

        assert isinstance(raised.value.__cause__, ConnectionLost)
        assert len(w.h.requests) == before

    async def test_a_join_fails_when_the_connection_is_lost_while_it_waits(self, w: World, scope: TaskScope):
        task = scope.spawn(outcome(w.rooms.join('lounge')), name='join')
        await let_the_loop_run()

        w.h.requests.fail_server(w.h.requests.generation, ConnectionLost(CloseReason.EOF))

        assert isinstance(await task, NotConnectedError)

    async def test_a_request_fails_when_the_connection_is_lost_while_it_waits(self, w: World, scope: TaskScope):
        await w.join()
        task = scope.spawn(outcome(w.rooms.send_message('lounge', 'hello')), name='say')
        await let_the_loop_run()

        w.h.requests.fail_server(w.h.requests.generation, ConnectionLost(CloseReason.EOF))

        assert isinstance(await task, NotConnectedError)

    async def test_what_is_sent_without_waiting_fails_too(self, w: World):
        await w.join()
        w.h.link.fail = True

        for call in (
            w.rooms.set_ticker('lounge', ''),
            w.rooms.drop_ownership('lounge'),
            w.rooms.set_public_chat(True),
            w.rooms.room_list(),
            w.rooms.leave('lounge'),
            w.rooms.add_member('lounge', 'bob'),
        ):
            with pytest.raises(NotConnectedError):
                await call


class TestRoomList:
    LIST = m.RoomList.Response(
        rooms=['lounge', 'jazz'], rooms_user_count=[10, 4],
        rooms_private_owned=['mine'], rooms_private_owned_user_count=[1],
        rooms_private=['theirs'], rooms_private_user_count=[2],
        rooms_private_operated=['theirs'],
    )  # fmt: skip

    async def test_the_list_is_returned(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.room_list(), name='list')
        await let_the_loop_run()
        assert w.sent == [m.RoomList.Request()]

        await w.h.receive(self.LIST)

        result = await task
        assert result == RoomList({'lounge': 10, 'jazz': 4}, {'mine': 1}, {'theirs': 2}, {'theirs': 2})
        assert w.events(RoomListUpdated) == [RoomListUpdated(result)]

    async def test_the_rooms_of_the_list_are_known(self, w: World):
        await w.h.receive(self.LIST)

        assert w.rooms.get('lounge').user_count == 10  # type: ignore[union-attr]
        assert not w.rooms.get('lounge').joined  # type: ignore[union-attr]
        assert w.rooms.get('mine').role is RoomRole.OWNER  # type: ignore[union-attr]
        assert w.rooms.get('theirs').role is RoomRole.OPERATOR  # type: ignore[union-attr]
        assert w.rooms.get('theirs').private  # type: ignore[union-attr]

    async def test_a_new_list_replaces_the_role_of_the_old_one(self, w: World):
        await w.h.receive(self.LIST)

        await w.h.receive(
            m.RoomList.Response(
                rooms=[],
                rooms_user_count=[],
                rooms_private_owned=[],
                rooms_private_owned_user_count=[],
                rooms_private=['mine', 'theirs'],
                rooms_private_user_count=[1, 2],
                rooms_private_operated=[],
            )  # fmt: skip
        )

        assert w.rooms.get('mine').role is RoomRole.MEMBER  # type: ignore[union-attr]
        assert w.rooms.get('mine').owner is None  # type: ignore[union-attr]
        assert w.rooms.get('theirs').role is RoomRole.MEMBER  # type: ignore[union-attr]

    async def test_a_new_list_leaves_the_others_of_a_room_alone(self, w: World):
        await w.h.receive(self.LIST)
        await w.h.receive(m.PrivateRoomMembers.Response('theirs', ['me', 'bob']))
        await w.h.receive(m.PrivateRoomOperators.Response('theirs', ['me', 'carol']))

        await w.h.receive(
            m.RoomList.Response(
                rooms=[],
                rooms_user_count=[],
                rooms_private_owned=[],
                rooms_private_owned_user_count=[],
                rooms_private=['theirs'],
                rooms_private_user_count=[2],
                rooms_private_operated=[],
            )  # fmt: skip
        )

        room = w.rooms.get('theirs')
        assert room.private_members == {'me', 'bob'}  # type: ignore[union-attr]
        assert room.operators == {'carol'}  # type: ignore[union-attr]
        assert room.role is RoomRole.MEMBER  # type: ignore[union-attr]

    async def test_a_room_that_is_public_now(self, w: World):
        await w.h.receive(self.LIST)

        await w.h.receive(m.RoomList.Response(['mine', 'theirs'], [1, 2], [], [], [], [], []))

        for name in ('mine', 'theirs'):
            room = w.rooms.get(name)
            assert room is not None and not room.private and room.role is RoomRole.NONE

    async def test_a_joined_room_that_left_the_list_is_not_ours_any_more(self, w: World):
        await w.h.receive(self.LIST)
        await w.join('mine')
        await w.join('theirs')

        await w.h.receive(m.RoomList.Response([], [], [], [], [], [], []))

        for name in ('mine', 'theirs'):
            room = w.rooms.get(name)
            assert room is not None and room.joined and room.role is RoomRole.NONE

    async def test_a_room_that_left_the_list_is_forgotten_unless_joined(self, w: World):
        await w.h.receive(self.LIST)
        await w.join('jazz')

        await w.h.receive(m.RoomList.Response(['lounge'], [10], [], [], [], [], []))

        assert w.rooms.get('jazz') is not None
        assert w.rooms.get('mine') is None

    async def test_the_count_of_a_joined_room_is_its_members(self, w: World):
        await w.h.receive(self.LIST)

        await w.join('lounge')

        assert w.rooms.get('lounge').user_count == 2  # type: ignore[union-attr]


class TestPrivateRooms:
    async def test_we_become_a_member(self, w: World):
        await w.h.receive(m.PrivateRoomGrantMembership.Response('secret', 'me'))
        await w.h.receive(m.PrivateRoomMembershipGranted.Response('secret'))

        assert w.events(RoomMembershipChanged) == [RoomMembershipChanged('secret', 'me', True)]
        room = w.rooms.get('secret')
        assert room is not None and room.private and room.role is RoomRole.MEMBER

    async def test_we_become_an_operator(self, w: World):
        await w.h.receive(m.PrivateRoomMembers.Response('secret', ['me']))
        w.clear()

        await w.h.receive(m.PrivateRoomOperatorGranted.Response('secret'))

        assert w.events(RoomOperatorChanged) == [RoomOperatorChanged('secret', 'me', True)]
        assert w.rooms.get('secret').role is RoomRole.OPERATOR  # type: ignore[union-attr]

        await w.h.receive(m.PrivateRoomOperatorRevoked.Response('secret'))

        assert w.rooms.get('secret').role is RoomRole.MEMBER  # type: ignore[union-attr]

    async def test_another_user_is_granted_and_revoked(self, w: World):
        await w.h.receive(m.PrivateRoomGrantMembership.Response('secret', 'bob'))
        await w.h.receive(m.PrivateRoomGrantOperator.Response('secret', 'bob'))

        room = w.rooms.get('secret')
        assert room is not None and room.private_members == {'bob'} and room.operators == {'bob'}

        await w.h.receive(m.PrivateRoomRevokeOperator.Response('secret', 'bob'))
        await w.h.receive(m.PrivateRoomRevokeMembership.Response('secret', 'bob'))

        assert [(type(e).__name__, e.granted) for e in w.h.events] == [  # type: ignore[attr-defined]
            ('RoomMembershipChanged', True),
            ('RoomOperatorChanged', True),
            ('RoomOperatorChanged', False),
            ('RoomMembershipChanged', False),
        ]

    async def test_losing_the_membership_forgets_a_room_that_is_not_joined(self, w: World):
        await w.h.receive(m.PrivateRoomMembers.Response('secret', ['me']))

        await w.h.receive(m.PrivateRoomMembershipRevoked.Response('secret'))

        assert w.rooms.get('secret') is None
        assert w.events(RoomMembershipChanged) == [RoomMembershipChanged('secret', 'me', False)]

    async def test_what_comes_after_losing_the_membership_does_not_bring_the_room_back(self, w: World):
        await w.h.receive(m.PrivateRoomMembers.Response('secret', ['me', 'bob']))
        await w.h.receive(m.PrivateRoomOperators.Response('secret', ['me']))
        await w.h.receive(m.PrivateRoomMembershipRevoked.Response('secret'))

        await w.h.receive(m.PrivateRoomOperatorRevoked.Response('secret'))
        await w.h.receive(m.PrivateRoomRevokeMembership.Response('secret', 'bob'))

        assert w.rooms.get('secret') is None

    async def test_the_lists_replace_the_members_and_operators(self, w: World):
        await w.h.receive(m.PrivateRoomMembers.Response('secret', ['bob', 'carol']))
        await w.h.receive(m.PrivateRoomOperators.Response('secret', ['bob']))

        room = w.rooms.get('secret')
        assert room is not None and room.private_members == {'bob', 'carol'} and room.operators == {'bob'}
        assert w.h.events == []

    async def test_an_operation_waits_for_the_echo(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.add_member('secret', 'bob'), name='add')
        await let_the_loop_run()
        assert w.sent == [m.PrivateRoomGrantMembership.Request('secret', 'bob')]

        await w.h.receive(m.PrivateRoomGrantMembership.Response('secret', 'bob'))
        await task

    async def test_dropping_the_membership_waits_for_the_revocation(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.drop_membership('secret'), name='drop')
        await let_the_loop_run()
        assert w.sent == [m.PrivateRoomDropMembership.Request('secret')]

        await w.h.receive(m.PrivateRoomMembershipRevoked.Response('secret'))
        await task


class TestSettings:
    async def test_the_invites_setting_is_made_again_with_the_next_session(self, w: World, scope: TaskScope):
        task = scope.spawn(w.rooms.set_private_room_invites(False), name='invites')
        await let_the_loop_run()
        assert w.sent == [m.TogglePrivateRoomInvites.Request(False)]
        await w.h.receive(m.TogglePrivateRoomInvites.Response(False))
        await task
        w.rooms.session_ended()
        w.clear()

        w.rooms.session_started(INFO)

        assert w.sent == [m.TogglePrivateRoomInvites.Request(False)]

    async def test_the_public_chat_setting_is_made_again_with_the_next_session(self, w: World):
        await w.rooms.set_public_chat(True)
        assert w.sent == [m.EnablePublicChat.Request()]
        w.rooms.session_ended()
        w.clear()

        w.rooms.session_started(INFO)

        assert w.sent == [m.EnablePublicChat.Request()]

    async def test_nothing_is_sent_for_a_setting_that_was_never_made(self, w: World):
        w.rooms.session_ended()
        w.clear()

        w.rooms.session_started(INFO)

        assert w.sent == []


def test_every_room_message_has_this_owner(scope: TaskScope, clock: ManualClock):
    world = World(scope, clock)

    owned = {message for message, owner in world.h.router.owners().items() if owner == 'rooms'}

    assert len(owned) == 22
