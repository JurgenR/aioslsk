"""Asking about users"""

import asyncio
from contextlib import AbstractContextManager, nullcontext

import pytest

from aioslsk._core.users.registry import FollowReason
from aioslsk._core.users.service import UserService
from aioslsk._core.users.share_lists import ListingReceiver
from aioslsk._model.config import Credentials, LimitsConfig, NetworkConfig
from aioslsk._model.enums import UploadPermission, UserStatus
from aioslsk._model.errors import PeerError, RequestTimeoutError
from aioslsk._model.events import UserInfoReceived
from aioslsk._model.shares import AudioAttributes, DirectoryListing, RemoteFile, SharesListing
from aioslsk._model.users import PeerAddress, UserInfo
from aioslsk._store.remote_shares import RemoteShareFiles
from aioslsk._transport.bodies import BodySink
from aioslsk._transport.connector import PeerConnector
from aioslsk._transport.decoder import Decoder
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.limits import RateLimits
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tickets import TicketGenerator
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol import share_list
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.primitives import Attribute, DirectoryData, FileData, UserStats
from tests.unit.core.users.helpers import INFO, Harness
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import let_the_loop_run

STATS = UserStats(avg_speed=1000, uploads=5, shared_file_count=20, shared_folder_count=2)


class Pool:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.fail: bool = False
        self.connected: list[PoolConnection] = []
        self.reachable: asyncio.Event = asyncio.Event()
        self.reachable.set()

    async def send(self, username: str, *messages: object) -> None:
        if self.fail:
            raise PeerError("cannot reach")

        self.sent.extend((username, message) for message in messages)

    async def get(self, username: str) -> 'PoolConnection':
        await self.reachable.wait()
        if self.fail:
            raise PeerError("cannot reach")

        connection = PoolConnection(self, username)
        return connection

    def connections(self, username: str) -> list['PoolConnection']:
        return [found for found in self.connected if found.username == username and not found.closed.done()]

    def busy(self, connection: object) -> AbstractContextManager[None]:
        return nullcontext()


class PoolConnection(FakeConnection):
    def __init__(self, pool: Pool, username: str) -> None:
        super().__init__(kind=Channel.PEER, username=username)
        self.pool = pool
        pool.connected.append(self)

    async def send(self, *messages: object) -> None:
        await self.pool.send(self.username or '', *messages)

    def abort(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        if not self.closed.done():
            self.closed.set_result(reason)

    @property
    def close_reason(self) -> CloseReason | None:
        return self.closed.result() if self.closed.done() else None

    @property
    def aborted(self) -> bool:
        return self.closed.done()


class Service:
    def __init__(self, scope: TaskScope, clock: ManualClock) -> None:
        self.h = Harness(scope, clock)
        self.pool = Pool()
        self.files = RemoteShareFiles()
        self.service = UserService(
            self.h.users,
            self.h.link,
            self.pool,
            self.h.requests,
            TicketGenerator(),
            self.h.events.append,
            scope,
            clock,
            self.files,
        )
        self.service.register_handlers(self.h.router)
        self.h.users.session_started(INFO)

    async def from_peer(self, username: str, message: object) -> None:
        connection = FakeConnection(kind=Channel.PEER, username=username)
        await self.h.router.dispatch(message, connection)  # type: ignore[arg-type]

    async def shares_from(self, connection: FakeConnection, message: m.PeerSharesReply.Request) -> None:
        """The list comes in the way that a connection gives it"""
        sink = self.begin(connection)
        await sink.write(message.serialize()[8:])
        sink.finish()

    def begin(self, connection: FakeConnection, size: int = 1000) -> BodySink:
        sink = self.h.requests.body_sink(connection, int(m.PeerSharesReply.Request.MESSAGE_ID), size)  # type: ignore[arg-type]
        assert sink is not None
        return sink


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


class TestUnknownStatus:
    async def test_a_status_that_is_not_known_is_offline_for_a_question(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_status('alice'), name='ask')
        await let_the_loop_run()

        await s.h.receive(m.GetUserStatus.Response('alice', 7, False))

        assert (await task).status is UserStatus.OFFLINE

    async def test_a_status_that_is_not_known_changes_nothing_for_a_followed_user(self, s: Service):
        s.h.users.follow('alice', FollowReason.ROOM)
        s.h.users.apply_status('alice', UserStatus.AWAY)

        await s.h.receive(m.GetUserStatus.Response('alice', 7, False))

        assert s.h.users.status('alice') is UserStatus.AWAY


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

    async def test_an_address_without_a_port_is_still_returned(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_address('alice'), name='ask')
        await let_the_loop_run()

        await s.h.receive(m.GetPeerAddress.Response('alice', '1.2.3.4', 0, 0, 0))

        assert await task == PeerAddress('1.2.3.4', 0, 0)

    async def test_the_lookup_of_a_connection_is_the_same_request(
        self, s: Service, scope: TaskScope, clock: ManualClock
    ):
        connector = PeerConnector(
            ConfigView.fixed(NetworkConfig()),
            ConfigView.fixed(Credentials('me', 'secret')),
            s.h.link,  # type: ignore[arg-type]
            s.h.requests,
            RateLimits(ConfigView.fixed(LimitsConfig()), clock),
            TicketGenerator(),
            Decoder(),
            scope,
            clock,
        )
        asking = scope.spawn(s.service.get_address('alice'), name='ask')
        connecting = scope.spawn(connector._find('alice'), name='find')
        await let_the_loop_run()

        assert s.h.link.sent == [m.GetPeerAddress.Request('alice')]
        await s.h.receive(m.GetPeerAddress.Response('alice', '1.2.3.4', 2234, 1, 2235))

        assert await asking == PeerAddress('1.2.3.4', 2234, 2235)
        assert (await connecting).host == '1.2.3.4'
        assert len(s.h.link.sent) == 1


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


def data(name: str, *attributes: Attribute) -> FileData:
    return FileData(1, name, 10, '', list(attributes))


def file(path: str, extension: str, **attributes: int) -> RemoteFile:
    return RemoteFile(path, 10, extension, AudioAttributes(**attributes))


class TestBrowsing:
    async def test_everything_that_is_shared(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.browse('alice', 300), name='ask')
        await let_the_loop_run()
        assert s.pool.sent == [('alice', m.PeerSharesRequest.Request())]

        reply = m.PeerSharesReply.Request(
            [DirectoryData('Music', []), DirectoryData('Music\\a.b\\', [data('1.MP3', Attribute(0, 320)), data('no')])],
            locked_directories=[DirectoryData('Private', [data('2.flac')])],
        )
        await s.shares_from(PoolConnection(s.pool, 'bob'), m.PeerSharesReply.Request([]))
        await s.shares_from(s.pool.connected[0], reply)

        assert await task == SharesListing(
            'alice',
            (
                DirectoryListing('Music', ()),
                DirectoryListing(
                    'Music\\a.b', (file('Music\\a.b\\1.MP3', 'mp3', bitrate=320), file('Music\\a.b\\no', ''))
                ),
            ),
            (DirectoryListing('Private', (file('Private\\2.flac', 'flac'),)),),
        )

    async def test_only_one_directory_and_what_is_below_it(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.browse('alice', 300, 'Music\\a\\'), name='ask')
        await let_the_loop_run()
        names = ['Music', 'Music\\a\\', 'Music\\a\\b', 'Music\\a b', 'music\\a', 'x\\Music\\a']
        await s.shares_from(
            s.pool.connected[0],
            m.PeerSharesReply.Request(
                [DirectoryData(name, [data('1')]) for name in names],
                locked_directories=[DirectoryData('Music\\a\\c', [data('2')]), DirectoryData('y', [])],
            ),
        )

        assert await task == SharesListing(
            'alice',
            (
                DirectoryListing('Music\\a', (file('Music\\a\\1', ''),)),
                DirectoryListing('Music\\a\\b', (file('Music\\a\\b\\1', ''),)),
            ),
            (DirectoryListing('Music\\a\\c', (file('Music\\a\\c\\2', ''),)),),
        )

    async def test_no_locked_directories(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.browse('alice', 300), name='ask')
        await let_the_loop_run()
        await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([], locked_directories=None))

        assert await task == SharesListing('alice', (), ())

    async def test_the_user_is_asked_once(self, s: Service, scope: TaskScope):
        tasks = [scope.spawn(s.service.browse('alice', 300), name='ask') for _ in range(2)]
        await let_the_loop_run()
        await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([]))

        assert await tasks[0] is await tasks[1]
        assert len(s.pool.sent) == 1

    async def test_how_long_it_waits(self, s: Service, scope: TaskScope, clock: ManualClock):
        task = scope.spawn(outcome(s.service.browse('alice', 300)), name='ask')
        await let_the_loop_run()

        await clock.advance(299)
        assert not task.done()
        await clock.advance(1)

        error = await task
        assert isinstance(error, RequestTimeoutError) and 'PeerSharesRequest' in str(error)
        assert s.pool.connected[0].aborted

    async def test_a_directory_with_many_files(self, s: Service, scope: TaskScope, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(share_list, 'STEP', 100)
        files = [data(f'{index}') for index in range(200_000 // 100)]
        reply = m.PeerSharesReply.Request([DirectoryData('a', files), DirectoryData('b', files[:1])])
        receiver = ListingReceiver('alice')
        receiver._reader = share_list.ShareListReader(part_size=1000)

        await receiver.receive(reply.serialize()[8:])
        receiver.complete()

        many, one = receiver.listing.directories
        assert [found.remote_path for found in many.files] == [f'a\\{index}' for index in range(2000)]
        assert one == DirectoryListing('b', (file('b\\0', ''),))

    async def test_a_second_question_waits_for_the_first(self, s: Service, scope: TaskScope, clock: ManualClock):
        """The reply does not say which of the two it answers"""
        first = scope.spawn(outcome(s.service.browse('alice', 10)), name='first')
        second = scope.spawn(s.service.browse('alice', 300), name='second')
        other = scope.spawn(s.service.browse('bob', 300), name='other')
        await let_the_loop_run()
        assert [username for username, _ in s.pool.sent] == ['alice', 'bob']

        # The time of the second begins when the user is asked again
        await clock.advance(10)
        await let_the_loop_run()
        assert isinstance(await first, RequestTimeoutError)
        assert [username for username, _ in s.pool.sent] == ['alice', 'bob', 'alice']
        await clock.advance(280)

        asked, _, again = s.pool.connected
        assert asked.aborted and not again.aborted
        await s.shares_from(again, m.PeerSharesReply.Request([DirectoryData('a', [])]))
        assert [found.directory for found in (await second).directories] == ['a']
        other.cancel()
        await asyncio.wait([other])
        await let_the_loop_run()
        assert len(s.service._share_lists._turns) == 0

    async def test_who_gives_up_closes_the_connection_that_it_comes_in_on(self, s: Service, scope: TaskScope):
        """The user answered over another one than it was asked on"""
        task = scope.spawn(s.service.browse('alice', 300), name='ask')
        await let_the_loop_run()
        answers = PoolConnection(s.pool, 'alice')
        await s.begin(answers).write(m.PeerSharesReply.Request([]).serialize()[8:-1])

        task.cancel()
        await asyncio.wait([task])
        await let_the_loop_run()

        assert s.pool.connected[0].aborted
        assert answers.aborted

    async def test_a_late_reply_is_not_the_answer_to_the_next_question(self, s: Service, scope: TaskScope, clock):
        """Not over the connection that was asked on, and not over another"""
        other, of_bob = PoolConnection(s.pool, 'alice'), PoolConnection(s.pool, 'bob')
        first = scope.spawn(outcome(s.service.browse('alice', 10)), name='first')
        await let_the_loop_run()
        asked = s.pool.connected[-1]
        await clock.advance(10)
        assert isinstance(await first, RequestTimeoutError)
        assert not of_bob.aborted

        second = scope.spawn(s.service.browse('alice', 300), name='second')
        await let_the_loop_run()
        for late in (asked, other):
            await s.shares_from(late, m.PeerSharesReply.Request([DirectoryData('old', [])]))

        await s.shares_from(s.pool.connected[-1], m.PeerSharesReply.Request([DirectoryData('new', [])]))
        assert [found.directory for found in (await second).directories] == ['new']

    async def test_what_comes_before_the_question_is_not_the_answer(self, s: Service, scope: TaskScope):
        s.pool.reachable.clear()
        other = PoolConnection(s.pool, 'alice')
        task = scope.spawn(s.service.browse('alice', 300), name='ask')
        await let_the_loop_run()
        await s.shares_from(other, m.PeerSharesReply.Request([DirectoryData('before', [])]))

        s.pool.reachable.set()
        await let_the_loop_run()
        await s.shares_from(s.pool.connected[-1], m.PeerSharesReply.Request([DirectoryData('after', [])]))
        assert [found.directory for found in (await task).directories] == ['after']

    @pytest.mark.parametrize('reason', [CloseReason.EOF, CloseReason.TIMEOUT])
    async def test_the_answer_comes_over_a_new_connection(
        self, s: Service, scope: TaskScope, clock: ManualClock, reason: CloseReason
    ):
        """A user that needs long to make the list, it does not matter which
        side closed the connection in the meantime
        """
        task = scope.spawn(s.service.browse('alice', 300), name='ask')
        await let_the_loop_run()
        s.pool.connected[0].abort(reason)
        await clock.advance(299)
        assert not task.done()

        await s.shares_from(PoolConnection(s.pool, 'alice'), m.PeerSharesReply.Request([DirectoryData('a', [])]))
        assert [found.directory for found in (await task).directories] == ['a']

    async def test_no_answer_comes_after_the_connection_was_lost(
        self, s: Service, scope: TaskScope, clock: ManualClock
    ):
        task = scope.spawn(outcome(s.service.browse('alice', 300)), name='ask')
        await let_the_loop_run()
        s.pool.connected[0].abort(CloseReason.EOF)
        await clock.advance(300)

        assert isinstance(await task, RequestTimeoutError)

    async def test_a_receiver_stops_inside_a_piece(self, monkeypatch: pytest.MonkeyPatch):
        """One piece can unpack to a lot"""
        monkeypatch.setattr(share_list, 'STEP', 100)
        receiver = ListingReceiver('alice')
        reply = m.PeerSharesReply.Request([DirectoryData(f'{index}', []) for index in range(10_000)])
        add = receiver._add
        monkeypatch.setattr(receiver, '_add', lambda parts: (add(parts), receiver.stop()))

        await receiver.receive(reply.serialize()[8:])

        assert 0 < len(receiver.listing.directories) < 100

    async def test_a_list_that_was_complete_leaves_the_connection_open(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.browse('alice', 300), name='ask')
        await let_the_loop_run()
        await s.shares_from(s.pool.connected[0], m.PeerSharesReply.Request([]))
        await task

        assert not s.pool.connected[0].aborted

    @pytest.mark.parametrize('end', ['lost', 'incomplete', 'damaged'])
    async def test_a_list_that_is_not_complete_is_an_error_at_once(self, s: Service, scope: TaskScope, end: str):
        task = scope.spawn(outcome(s.service.browse('alice', 300)), name='ask')
        await let_the_loop_run()
        sink = s.begin(s.pool.connected[0])
        whole = m.PeerSharesReply.Request([DirectoryData('a', [data('1')])]).serialize()[8:]
        if end == 'damaged':
            await sink.write(b'not a list')

        else:
            await sink.write(whole[:-1])
            if end == 'lost':
                sink.fail(ConnectionLost(CloseReason.EOF))

            else:
                sink.finish()

        assert type(await task) is PeerError

    async def test_an_unreachable_user_is_an_error(self, s: Service):
        s.pool.fail = True

        with pytest.raises(PeerError):
            await s.service.browse('alice', 300)

        with pytest.raises(PeerError):
            await s.service.get_directory('alice', 'Music')


class TestDirectory:
    async def test_the_files_in_it(self, s: Service, scope: TaskScope):
        first = scope.spawn(s.service.get_directory('alice', 'Music\\a\\'), name='first')
        second = scope.spawn(s.service.get_directory('alice', 'Music'), name='second')
        await let_the_loop_run()
        tickets = {message.directory: message.ticket for _, message in s.pool.sent}
        assert set(tickets) == {'Music\\a', 'Music'} and len(set(tickets.values())) == 2

        # The answers come in another order, and one has more than was asked
        music = [DirectoryData('Music\\x', [data('0')]), DirectoryData('Music\\', [data('2.ogg')])]
        await s.from_peer('alice', m.PeerDirectoryContentsReply.Request(tickets['Music'], 'Music', music))
        album = [DirectoryData('Music\\a', [data('1')])]
        await s.from_peer('alice', m.PeerDirectoryContentsReply.Request(tickets['Music\\a'], 'Music\\a', album))

        assert await first == DirectoryListing('Music\\a', (file('Music\\a\\1', ''),))
        assert await second == DirectoryListing('Music', (file('Music\\2.ogg', 'ogg'),))

    async def test_one_that_is_sent_in_parts(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_directory('alice', 'Music'), name='ask')
        await let_the_loop_run()
        ticket = s.pool.sent[0][1].ticket  # type: ignore[attr-defined]
        parts = [
            DirectoryData('Music', [data('b'), data('a')]),
            DirectoryData('Music\\x', [data('0')]),
            DirectoryData('Music\\', [data('c'), data('b')]),
        ]
        await s.from_peer('alice', m.PeerDirectoryContentsReply.Request(ticket, 'Music', parts))

        assert [found.remote_path for found in (await task).files] == ['Music\\b', 'Music\\a', 'Music\\c']

    async def test_one_that_is_not_shared(self, s: Service, scope: TaskScope):
        task = scope.spawn(s.service.get_directory('alice', 'Nothing'), name='ask')
        await let_the_loop_run()
        ticket = s.pool.sent[0][1].ticket  # type: ignore[attr-defined]
        await s.from_peer('alice', m.PeerDirectoryContentsReply.Request(ticket, 'Nothing', []))

        assert await task == DirectoryListing('Nothing', ())

    async def test_no_answer_is_a_timeout(self, s: Service, scope: TaskScope, clock: ManualClock):
        task = scope.spawn(outcome(s.service.get_directory('alice', 'Music')), name='ask')
        await let_the_loop_run()

        await clock.advance(30)

        assert isinstance(await task, RequestTimeoutError)
