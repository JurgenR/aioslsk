"""Asking about users"""

import pytest

from aioslsk._core.users.registry import FollowReason
from aioslsk._core.users.service import UserService
from aioslsk._model.enums import UploadPermission, UserStatus
from aioslsk._model.errors import PeerError, RequestTimeoutError
from aioslsk._model.events import UserInfoReceived
from aioslsk._model.users import PeerAddress, UserInfo
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.primitives import UserStats
from tests.unit.core.users.helpers import INFO, Harness
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import let_the_loop_run

STATS = UserStats(avg_speed=1000, uploads=5, shared_file_count=20, shared_folder_count=2)


class Pool:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.fail: bool = False

    async def send(self, username: str, *messages: object) -> None:
        if self.fail:
            raise PeerError("cannot reach")

        self.sent.extend((username, message) for message in messages)


class Service:
    def __init__(self, scope: TaskScope, clock: ManualClock) -> None:
        self.h = Harness(scope, clock)
        self.pool = Pool()
        self.service = UserService(
            self.h.users,
            self.h.link,
            self.pool,
            self.h.requests,
            self.h.events.append,
            scope,
            clock,
        )
        self.service.register_handlers(self.h.router)
        self.h.users.session_started(INFO)

    async def from_peer(self, username: str, message: object) -> None:
        connection = FakeConnection(kind=Channel.PEER, username=username)
        await self.h.router.dispatch(message, connection)  # type: ignore[arg-type]


@pytest.fixture
async def s(scope: TaskScope, clock: ManualClock) -> Service:
    service = Service(scope, clock)
    await let_the_loop_run()
    service.h.link.sent.clear()
    service.h.events.clear()
    return service


async def outcome(coro) -> object:
    try:
        return await coro

    except Exception as exc:
        return exc


class TestStatus:
    async def test_the_status_is_asked_and_returned(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_status('alice'), name='ask')
        await let_the_loop_run()
        assert s.h.link.sent == [m.GetUserStatus.Request('alice')]

        await s.h.receive(m.GetUserStatus.Response('alice', UserStatus.AWAY.value, True))

        info = await task
        assert (info.username, info.status, info.privileged) == ('alice', UserStatus.AWAY, True)

    async def test_the_snapshot_of_a_followed_user_is_updated(self, s: Service, scope: TaskScope):
        s.h.users.follow('alice', FollowReason.WATCH)
        task = scope.spawn(s.service.get_status('alice'), name='ask')
        await let_the_loop_run()

        await s.h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, False))
        await task

        assert s.h.users.snapshot('alice').status is UserStatus.ONLINE  # type: ignore[union-attr]

    async def test_ourselves_are_not_asked(self, s: Service):
        info = await s.service.get_status('me')

        assert info.status is UserStatus.ONLINE
        assert s.h.link.sent == []

    async def test_the_same_question_is_asked_once(self, s: Service, scope: TaskScope):
        first = scope.spawn(s.service.get_status('alice'), name='first')
        second = scope.spawn(s.service.get_status('alice'), name='second')
        await let_the_loop_run()

        await s.h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, False))

        assert await first == await second
        assert s.h.link.sent == [m.GetUserStatus.Request('alice')]

    async def test_no_answer_is_a_timeout(self, s: Service, scope: TaskScope, clock: ManualClock):
        task = scope.spawn(outcome(s.service.get_status('alice')), name='ask')
        await let_the_loop_run()

        await clock.advance(10)

        assert isinstance(await task, RequestTimeoutError)


class TestStats:
    async def test_the_stats_are_asked_and_returned(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_stats('alice'), name='ask')
        await let_the_loop_run()
        assert s.h.link.sent == [m.GetUserStats.Request('alice')]

        await s.h.receive(m.GetUserStats.Response('alice', STATS))

        stats = await task
        assert (stats.avg_speed, stats.uploads, stats.shared_files, stats.shared_folders) == (1000, 5, 20, 2)


class TestAddress:
    async def test_the_address_is_returned(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_address('alice'), name='ask')
        await let_the_loop_run()

        await s.h.receive(m.GetPeerAddress.Response('alice', '1.2.3.4', 2234, 1, 2235))

        assert await task == PeerAddress('1.2.3.4', 2234, 2235)

    async def test_a_user_that_is_not_online_has_none(self, s: Service, scope: TaskScope):
        task = scope.spawn(outcome(s.service.get_address('alice')), name='ask')
        await let_the_loop_run()

        await s.h.receive(m.GetPeerAddress.Response('alice', '0.0.0.0', 0))

        assert isinstance(await task, PeerError)


class TestInfo:
    REPLY = m.PeerUserInfoReply.Request(
        description='hello', has_picture=True, picture=b'img', upload_slots=3, queue_size=4,
        has_slots_free=True, upload_permissions=1,
    )  # fmt: skip

    async def test_the_info_is_asked_from_the_user(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_info('alice'), name='ask')
        await let_the_loop_run()
        assert s.pool.sent == [('alice', m.PeerUserInfoRequest.Request())]

        await s.from_peer('alice', self.REPLY)

        expected = UserInfo('alice', 'hello', b'img', 3, 4, True, UploadPermission.EVERYONE)
        assert await task == expected
        assert s.h.events == [UserInfoReceived('alice', expected)]

    async def test_a_reply_without_a_picture_has_none(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_info('alice'), name='ask')
        await let_the_loop_run()

        await s.from_peer('alice', m.PeerUserInfoReply.Request('hi', False, None, 0, 0, False, None))

        info = await task
        assert info.picture is None and info.upload_permissions is None

    async def test_an_unreachable_user_is_an_error(self, s: Service):
        s.pool.fail = True

        with pytest.raises(PeerError):
            await s.service.get_info('alice')

    async def test_no_answer_is_a_timeout(self, s: Service, scope: TaskScope, clock: ManualClock):
        task = scope.spawn(outcome(s.service.get_info('alice')), name='ask')
        await let_the_loop_run()

        await clock.advance(30)

        assert isinstance(await task, RequestTimeoutError)

    async def test_a_reply_that_was_not_asked_for_is_published(self, s: Service):
        await s.from_peer('alice', self.REPLY)

        assert [type(event) for event in s.h.events] == [UserInfoReceived]

    def test_the_reply_is_owned_by_the_users(self, s: Service):
        assert s.h.router.owners()[m.PeerUserInfoReply.Request] == 'users'


class TestWatching:
    async def test_the_watch_returns_when_the_server_answered(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.watch('alice'), name='watch')
        await let_the_loop_run()
        assert not task.done()
        assert s.h.link.sent == [m.AddUser.Request('alice')]

        await s.h.receive(m.AddUser.Response('alice', True, UserStatus.ONLINE.value, STATS))
        await task

        assert s.h.users.snapshot('alice').status is UserStatus.ONLINE  # type: ignore[union-attr]
        assert s.h.users.snapshot('alice').watched  # type: ignore[union-attr]

    async def test_a_user_that_is_known_is_not_waited_for(self, s: Service):
        s.h.users.follow('alice', FollowReason.TRANSFER)
        await s.h.receive(m.AddUser.Response('alice', True, UserStatus.ONLINE.value, STATS))

        await s.service.watch('alice')

        assert s.h.users.snapshot('alice').watched  # type: ignore[union-attr]

    async def test_a_server_that_does_not_answer_does_not_fail_the_watch(
        self, s: Service, scope: TaskScope, clock: ManualClock
    ):
        task = scope.spawn(s.service.watch('alice'), name='watch')
        await let_the_loop_run()

        await clock.advance(10)
        await task

        assert s.h.users.is_followed('alice')
        # the tracker asks again and is answered
        await clock.advance(5)
        await s.h.receive(m.AddUser.Response('alice', True, UserStatus.ONLINE.value, STATS))

    async def test_a_cancelled_watch_gives_back_what_it_took(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.watch('alice'), name='watch')
        await let_the_loop_run()
        assert s.h.users.is_followed('alice')

        task.cancel()
        await let_the_loop_run()

        assert task.cancelled()
        assert not s.h.users.is_followed('alice')
        assert s.h.link.sent[-1] == m.RemoveUser.Request('alice')

    async def test_a_cancelled_watch_leaves_the_other_reasons_alone(self, s: Service, scope: TaskScope):
        s.h.users.follow('alice', FollowReason.FRIEND)
        first = scope.spawn(s.service.watch('alice'), name='first')
        await let_the_loop_run()
        second = scope.spawn(s.service.watch('alice'), name='second')
        await let_the_loop_run()

        first.cancel()
        await let_the_loop_run()

        assert s.h.users.is_followed('alice')
        assert m.RemoveUser.Request('alice') not in s.h.link.sent
        await s.h.receive(m.AddUser.Response('alice', True, UserStatus.ONLINE.value, STATS))
        await second
        assert s.h.users.snapshot('alice').watched  # type: ignore[union-attr]
        s.service.unwatch('alice')
        assert s.h.users.is_followed('alice')
        assert not s.h.users.snapshot('alice').watched  # type: ignore[union-attr]

    async def test_the_watch_is_given_up(self, s: Service):
        s.h.users.follow('alice', FollowReason.TRANSFER)
        await s.h.receive(m.AddUser.Response('alice', True, UserStatus.ONLINE.value, STATS))
        await s.service.watch('alice')

        s.service.unwatch('alice')

        assert not s.h.users.snapshot('alice').watched  # type: ignore[union-attr]
        assert s.h.users.is_followed('alice')

    async def test_a_watch_that_exists_is_followed_without_waiting(self, s: Service):
        s.service.rewatch('alice')
        s.service.rewatch('alice')

        assert s.h.users.is_followed('alice')
        assert s.h.users.snapshot('alice').watched  # type: ignore[union-attr]
        s.service.unwatch('alice')
        s.service.unwatch('alice')
        assert not s.h.users.is_followed('alice')


class TestPrivileges:
    async def test_privileges_are_given(self, s: Service):
        s.service.give_privileges('alice', 3)

        assert s.h.link.sent == [m.GiveUserPrivileges.Request('alice', 3)]
