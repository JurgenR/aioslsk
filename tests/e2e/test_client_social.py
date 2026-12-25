"""Users, chat, rooms and interests through real clients and the mock server

Time is the test's: the delay before a reconnect passes with
``clock.advance()``, the sockets are real
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace

import pytest
import pytest_asyncio

from aioslsk import (
    BlockFlag,
    Client,
    ClientState,
    Config,
    Credentials,
    RoomLeftReason,
    RoomRole,
    UploadPermission,
    UserInfo,
    UserStatus,
)
from aioslsk._model.config import InterestsConfig, NetworkConfig, Reconnect, RoomsConfig, UserInfoConfig, UsersConfig
from aioslsk._transport.connection import MessageConnection
from aioslsk._transport.errors import ConnectionLost
from aioslsk._util.clock import ManualClock
from aioslsk.errors import ClientStoppedError, NotConnectedError, RoomJoinError
from aioslsk.events import (
    Event,
    FriendAdded,
    PrivateMessageReceived,
    PublicChatMessageReceived,
    RoomJoined,
    RoomLeft,
    RoomMembershipChanged,
    RoomMessageReceived,
    RoomTickerChanged,
    RoomUserJoined,
    RoomUserLeft,
    UserBlocked,
    UserInfoReceived,
    UserInterestsReceived,
    UserStatusChanged,
    UserUnwatched,
    UserWatched,
)
from aioslsk.protocol import messages as m
from tests.e2e.mock.server import MockServer
from tests.e2e.test_mock_server import free_port
from tests.waiting import eventually, let_the_loop_run

LOCALHOST = '127.0.0.1'
RECONNECT = Reconnect(enabled=True, initial_delay=10, max_delay=100)
ENOUGH = 120


class Person:
    """A client and the events it published"""

    def __init__(self, client: Client) -> None:
        self.client = client
        self.events: list[Event] = []
        client.events.on(Event, self.events.append)

    def of(self, kind: type) -> list:
        return [event for event in self.events if isinstance(event, kind)]

    async def saw(self, kind: type, count: int = 1) -> None:
        await eventually(lambda: len(self.of(kind)) >= count)

    async def forget(self) -> None:
        await let_the_loop_run()
        self.events.clear()


@pytest_asyncio.fixture
async def mock_server() -> AsyncIterator[tuple[MockServer, int]]:
    port = free_port()
    server = MockServer(hostname=LOCALHOST, ports={port})
    await server.connect(start_serving=True)
    yield server, port
    await server.disconnect()


@pytest_asyncio.fixture
async def start(mock_server: tuple[MockServer, int], clock: ManualClock) -> AsyncIterator[Callable[..., object]]:
    _, port = mock_server
    started: list[Client] = []

    class ManualClient(Client):
        _strict = True

        def _make_clock(self) -> ManualClock:
            return clock

    async def make(name: str, **config: object) -> Person:
        full = Config(
            Credentials(name, 'secret'),
            NetworkConfig(
                server_host=LOCALHOST,
                server_port=port,
                listening_port=0,
                obfuscated_port=0,
                upnp=False,
                reconnect=RECONNECT,
            ),
            **config,  # type: ignore[arg-type]
        )
        client = ManualClient(full)
        started.append(client)
        person = Person(client)
        await client.start()
        return person

    yield make  # type: ignore[misc]
    for client in started:
        await client.stop()


async def drop(server: MockServer, name: str) -> None:
    peer = server.find_peer_by_name(name)
    assert peer is not None
    await peer.disconnect()


async def reconnected(person: Person, clock: ManualClock) -> None:
    await eventually(lambda: person.client.state is ClientState.RECONNECTING)
    await clock.advance(ENOUGH)
    await eventually(lambda: person.client.state is ClientState.READY)
    await let_the_loop_run()


class TestWatching:
    async def test_a_watch_has_the_status_and_stats_of_the_user(self, start):
        await start('bob')
        alice = await start('alice')

        watch = await alice.client.users.watch('bob')

        snapshot = watch.snapshot()
        assert snapshot is not None
        assert snapshot.status is UserStatus.ONLINE
        assert snapshot.stats is not None
        assert snapshot.watched
        assert alice.client.users.get('bob') == snapshot
        await watch.cancel()

    async def test_a_user_that_goes_offline_is_a_status_change(self, start):
        bob = await start('bob')
        alice = await start('alice')
        watch = await alice.client.users.watch('bob')
        await alice.forget()

        await bob.client.stop()
        await alice.saw(UserStatusChanged)

        assert alice.client.users.get('bob').status is UserStatus.OFFLINE  # type: ignore[union-attr]
        assert alice.of(UserStatusChanged) == [UserStatusChanged('bob', UserStatus.ONLINE)]
        await watch.cancel()

    async def test_a_user_that_does_not_exist_is_offline(self, start):
        alice = await start('alice')

        async with await alice.client.users.watch('nobody') as watch:
            assert watch.snapshot().status is UserStatus.OFFLINE  # type: ignore[union-attr]

    async def test_watches_are_counted(self, start, mock_server):
        server, _ = mock_server
        await start('bob')
        alice = await start('alice')
        first = await alice.client.users.watch('bob')
        second = await alice.client.users.watch('bob')
        await alice.saw(UserWatched)

        await first.cancel()
        await let_the_loop_run()
        assert alice.client.users.get('bob') is not None
        assert alice.of(UserUnwatched) == []
        assert 'bob' in server.find_user_by_name('alice').added_users

        await second.cancel()
        await alice.saw(UserUnwatched)
        await eventually(lambda: 'bob' not in server.find_user_by_name('alice').added_users)

        assert alice.client.users.get('bob') is None
        assert alice.of(UserWatched) == [UserWatched('bob')]

    async def test_the_status_and_stats_can_be_asked_for(self, start):
        await start('bob')
        alice = await start('alice')

        status = await alice.client.users.get_status('bob')
        stats = await alice.client.users.get_stats('bob')

        assert (status.username, status.status) == ('bob', UserStatus.ONLINE)
        assert stats.shared_files >= 0
        assert alice.client.users.get('bob') is None  # asking does not follow

    async def test_ourselves_are_followed(self, start):
        alice = await start('alice')

        await eventually(lambda: alice.client.users.get('alice') is not None)

        assert alice.client.users.get('alice').status is UserStatus.ONLINE  # type: ignore[union-attr]
        assert (await alice.client.users.get_status('alice')).status is UserStatus.ONLINE

    async def test_the_address_of_a_user(self, start):
        await start('bob')
        alice = await start('alice')

        address = await alice.client.users.get_address('bob')

        assert address.host == LOCALHOST
        assert address.port > 0

    async def test_the_info_of_a_user_comes_from_the_user(self, start):
        bob = await start('bob')
        alice = await start('alice')
        config = UserInfoConfig('Hello there', b'picture')
        await bob.client.update_config(replace(bob.client.config, info=config))

        info = await alice.client.users.get_info('bob')

        assert info == UserInfo('bob', 'Hello there', b'picture', 2, 0, True, UploadPermission.NO_ONE)
        assert alice.of(UserInfoReceived) == [UserInfoReceived('bob', info)]

    async def test_stopping_ends_a_question_to_a_peer_that_does_not_answer(self, start):
        bob = await start('bob')
        alice = await start('alice')
        received: list[str | None] = []
        del bob.client._run.router._handlers[m.PeerUserInfoRequest.Request]
        bob.client._run.router.register(
            m.PeerUserInfoRequest.Request,
            lambda message, connection: received.append(connection.username),
            owner='silent-peer',
        )
        asked = asyncio.ensure_future(alice.client.users.get_info('bob'))
        await eventually(lambda: received)
        assert not asked.done()

        await alice.client.stop()

        with pytest.raises(ClientStoppedError):
            await asked

    async def test_a_friend_is_followed_and_blocking_is_a_setting(self, start):
        await start('bob')
        alice = await start('alice')

        await alice.client.users.add_friend('bob')
        await alice.client.users.block('carol', BlockFlag.MESSAGES)
        await eventually(lambda: (alice.client.users.get('bob') or None) and alice.client.users.get('bob').status)

        snapshot = alice.client.users.get('bob')
        assert snapshot is not None and snapshot.friend and not snapshot.watched
        assert alice.of(FriendAdded) == [FriendAdded('bob')]
        assert alice.of(UserBlocked) == [UserBlocked('carol')]
        assert alice.client.users.friends == {'bob'}
        assert dict(alice.client.users.blocked) == {'carol': BlockFlag.MESSAGES}

    async def test_the_friends_of_the_configuration_are_followed_at_the_start(self, start):
        await start('bob')

        alice = await start('alice', users=UsersConfig(friends=frozenset({'bob'})))

        await eventually(lambda: alice.client.users.get('bob') and alice.client.users.get('bob').status)
        assert alice.client.users.get('bob').friend  # type: ignore[union-attr]

    async def test_a_watch_survives_a_disconnect(self, start, mock_server, clock):
        server, _ = mock_server
        await start('bob')
        alice = await start('alice')
        watch = await alice.client.users.watch('bob')
        await alice.forget()

        await drop(server, 'alice')
        await eventually(lambda: alice.client.state is ClientState.RECONNECTING)
        assert watch.snapshot() is None
        assert alice.client.users.get('bob') is None
        assert alice.of(UserStatusChanged) == []  # a reset is not a change

        await clock.advance(ENOUGH)
        await eventually(lambda: watch.snapshot() is not None and watch.snapshot().status is not None)

        assert watch.snapshot().status is UserStatus.ONLINE  # type: ignore[union-attr]
        assert [e for e in alice.of(UserStatusChanged) if e.user == 'bob'] == [UserStatusChanged('bob', None)]
        await watch.cancel()

    async def test_a_watch_survives_stopping_and_starting(self, start, mock_server):
        server, _ = mock_server
        await start('bob')
        alice = await start('alice')
        watch = await alice.client.users.watch('bob')
        second = await alice.client.users.watch('bob')
        await alice.client.stop()
        assert watch.active

        await alice.client.start()
        await eventually(lambda: watch.snapshot() is not None and watch.snapshot().status is not None)

        assert watch.snapshot().status is UserStatus.ONLINE  # type: ignore[union-attr]
        assert watch.snapshot().watched  # type: ignore[union-attr]
        assert 'bob' in server.find_user_by_name('alice').added_users
        await watch.cancel()
        await let_the_loop_run()
        assert alice.client.users.get('bob') is not None
        assert 'bob' in server.find_user_by_name('alice').added_users
        await second.cancel()
        await eventually(lambda: 'bob' not in server.find_user_by_name('alice').added_users)
        assert alice.client.users.get('bob') is None

    async def test_a_watch_cancelled_while_stopped_is_not_followed_again(self, start, mock_server):
        server, _ = mock_server
        await start('bob')
        alice = await start('alice')
        kept = await alice.client.users.watch('bob')
        dropped = await alice.client.users.watch('carol')
        await alice.client.stop()

        await dropped.cancel()
        await alice.client.start()
        await eventually(lambda: kept.snapshot() is not None and kept.snapshot().status is not None)

        assert alice.client.users.get('carol') is None
        assert 'carol' not in server.find_user_by_name('alice').added_users
        await kept.cancel()

    async def test_a_stopped_client_refuses(self, start):
        alice = await start('alice')
        await alice.client.stop()

        with pytest.raises(ClientStoppedError):
            await alice.client.users.watch('bob')


class TestChat:
    async def test_a_message_arrives(self, start):
        bob = await start('bob')
        alice = await start('alice')

        await alice.client.chat.send('bob', 'hello there')
        await bob.saw(PrivateMessageReceived)

        message = bob.of(PrivateMessageReceived)[0]
        assert (message.username, message.text, message.from_server) == ('alice', 'hello there', False)

    async def test_a_message_goes_to_several_users(self, start):
        bob = await start('bob')
        carol = await start('carol')
        alice = await start('alice')
        # The server only passes it on to the users that watch the sender
        bob_watch = await bob.client.users.watch('alice')
        carol_watch = await carol.client.users.watch('alice')

        await alice.client.chat.send_many(['bob', 'carol'], 'hi all')
        await bob.saw(PrivateMessageReceived)
        await carol.saw(PrivateMessageReceived)

        assert bob.of(PrivateMessageReceived)[0].text == 'hi all'
        await bob_watch.cancel()
        await carol_watch.cancel()

    async def test_a_blocked_user_is_not_heard(self, start):
        bob = await start('bob', users=UsersConfig(blocked={'alice': BlockFlag.MESSAGES}))
        alice = await start('alice')
        carol = await start('carol')

        await alice.client.chat.send('bob', 'dropped')
        await carol.client.chat.send('bob', 'heard')
        await bob.saw(PrivateMessageReceived)
        await let_the_loop_run()

        assert [m.text for m in bob.of(PrivateMessageReceived)] == ['heard']

    async def test_messages_are_not_lost_while_offline(self, start, mock_server):
        server, _ = mock_server
        alice = await start('alice')
        bob = await start('bob')
        await bob.client.stop()

        await alice.client.chat.send('bob', 'later')
        await let_the_loop_run()
        bob = await start('bob')
        await bob.saw(PrivateMessageReceived)

        assert bob.of(PrivateMessageReceived)[0].text == 'later'


class TestRooms:
    async def test_joining_and_leaving(self, start):
        alice = await start('alice')

        room = await alice.client.rooms.join('lounge')

        assert room.joined and set(room.members) == {'alice'}
        assert [r.name for r in alice.client.rooms.joined] == ['lounge']
        assert alice.of(RoomJoined) == [RoomJoined('lounge')]
        assert [s.name for s in alice.client.rooms.members('lounge')] == ['alice']

        await alice.client.rooms.leave('lounge')
        await alice.saw(RoomLeft)

        assert alice.of(RoomLeft) == [RoomLeft('lounge', RoomLeftReason.REQUESTED)]
        assert alice.client.rooms.joined == []

    async def test_the_members_are_users_with_data(self, start):
        bob = await start('bob')
        await bob.client.rooms.join('lounge')
        alice = await start('alice')

        room = await alice.client.rooms.join('lounge')
        bob_snapshot = alice.client.users.get('bob')

        assert set(room.members) == {'alice', 'bob'}
        assert bob_snapshot is not None and bob_snapshot.status is UserStatus.ONLINE
        assert bob_snapshot.stats is not None
        assert not bob_snapshot.watched

    async def test_other_users_come_and_go(self, start):
        alice = await start('alice')
        await alice.client.rooms.join('lounge')
        bob = await start('bob')

        await bob.client.rooms.join('lounge')
        await alice.saw(RoomUserJoined)
        assert set(alice.client.rooms.get('lounge').members) == {'alice', 'bob'}  # type: ignore[union-attr]

        await bob.client.rooms.leave('lounge')
        await alice.saw(RoomUserLeft)

        assert alice.of(RoomUserJoined) == [RoomUserJoined('lounge', 'bob')]
        assert alice.of(RoomUserLeft) == [RoomUserLeft('lounge', 'bob')]
        assert alice.client.users.get('bob') is None

    async def test_messages_and_tickers(self, start):
        bob = await start('bob')
        await bob.client.rooms.join('lounge')
        alice = await start('alice')
        await alice.client.rooms.join('lounge')

        await alice.client.rooms.send_message('lounge', 'hello room')
        await alice.client.rooms.set_ticker('lounge', 'busy')
        await bob.saw(RoomMessageReceived)
        await bob.saw(RoomTickerChanged)

        message = bob.of(RoomMessageReceived)[0]
        assert (message.room, message.user, message.text) == ('lounge', 'alice', 'hello room')
        assert bob.of(RoomTickerChanged) == [RoomTickerChanged('lounge', 'alice', 'busy')]
        assert bob.client.rooms.get('lounge').tickers == {'alice': 'busy'}  # type: ignore[union-attr]

    async def test_the_room_list(self, start):
        alice = await start('alice')
        await alice.client.rooms.join('lounge')
        bob = await start('bob')

        listing = await bob.client.rooms.list()

        assert listing.public['lounge'] == 1
        assert bob.client.rooms.get('lounge').user_count == 1  # type: ignore[union-attr]

    async def test_the_public_chat_is_received_when_enabled(self, start):
        bob = await start('bob')
        await bob.client.rooms.set_public_chat(True)
        alice = await start('alice')
        await alice.client.rooms.join('lounge')

        await alice.client.rooms.send_message('lounge', 'to everyone')
        await bob.saw(PublicChatMessageReceived)

        assert bob.of(PublicChatMessageReceived)[0].room_name == 'lounge'

    async def test_private_rooms(self, start):
        alice = await start('alice')
        bob = await start('bob')

        room = await alice.client.rooms.join('secret', private=True)
        assert room.private and room.owner == 'alice' and room.role is RoomRole.OWNER

        await bob.client.rooms.set_private_room_invites(True)
        await alice.client.rooms.add_member('secret', 'bob')
        await bob.saw(RoomMembershipChanged)

        assert bob.of(RoomMembershipChanged) == [RoomMembershipChanged('secret', 'bob', True)]
        assert bob.client.rooms.get('secret').role is RoomRole.MEMBER  # type: ignore[union-attr]
        joined = await bob.client.rooms.join('secret')
        assert joined.private and joined.owner == 'alice'

        await alice.client.rooms.add_operator('secret', 'bob')
        await eventually(lambda: bob.client.rooms.get('secret').role is RoomRole.OPERATOR)

        await alice.client.rooms.remove_member('secret', 'bob')
        await eventually(lambda: bob.client.rooms.get('secret') is None or not bob.client.rooms.get('secret').joined)

    async def test_giving_up_what_we_are_in_a_private_room(self, start, mock_server):
        server, _ = mock_server
        alice = await start('alice')
        bob = await start('bob')
        await alice.client.rooms.join('secret', private=True)
        await bob.client.rooms.set_private_room_invites(True)
        await alice.client.rooms.add_member('secret', 'bob')
        await bob.saw(RoomMembershipChanged)
        await bob.client.rooms.join('secret')

        await alice.client.rooms.add_operator('secret', 'bob')
        await eventually(lambda: bob.client.rooms.get('secret').role is RoomRole.OPERATOR)
        await alice.client.rooms.remove_operator('secret', 'bob')
        await eventually(lambda: bob.client.rooms.get('secret').role is RoomRole.MEMBER)
        assert alice.client.rooms.get('secret').operators == frozenset()  # type: ignore[union-attr]

        await bob.client.rooms.drop_membership('secret')
        await eventually(lambda: not bob.client.rooms.joined)
        await eventually(lambda: 'bob' not in alice.client.rooms.get('secret').private_members)

        await alice.client.rooms.drop_ownership('secret')
        await eventually(lambda: server.find_room_by_name('secret').owner is None)

    async def test_a_stranger_cannot_join_a_private_room(self, start):
        alice = await start('alice')
        bob = await start('bob')
        await alice.client.rooms.join('secret', private=True)

        with pytest.raises(RoomJoinError):
            await bob.client.rooms.join('secret')

    async def test_the_rooms_of_the_settings_are_joined_at_the_start(self, start):
        alice = await start('alice', rooms=RoomsConfig(auto_join=('one', 'two')))

        await alice.saw(RoomJoined, 2)

        assert {r.name for r in alice.client.rooms.joined} == {'one', 'two'}
        assert alice.client.rooms.get('one').auto_join  # type: ignore[union-attr]

    async def test_an_empty_auto_join_joins_nothing(self, start):
        alice = await start('alice')
        await let_the_loop_run(100)

        assert alice.client.rooms.joined == []
        assert alice.of(RoomJoined) == []


class TestRoomsAndTheConnection:
    async def test_every_room_is_left_on_a_disconnect_and_joined_again(self, start, mock_server, clock):
        server, _ = mock_server
        alice = await start('alice', rooms=RoomsConfig(auto_join=('one',)))
        await alice.saw(RoomJoined)
        await alice.client.rooms.join('two')
        bob = await start('bob')
        await bob.client.rooms.join('two')
        await alice.forget()

        await drop(server, 'alice')
        await eventually(lambda: alice.client.state is ClientState.RECONNECTING)
        await alice.saw(RoomLeft, 2)

        assert {(e.room, e.reason) for e in alice.of(RoomLeft)} == {
            ('one', RoomLeftReason.DISCONNECTED),
            ('two', RoomLeftReason.DISCONNECTED),
        }
        assert alice.of(RoomUserLeft) == []
        assert alice.client.rooms.joined == []
        assert alice.client.rooms.get('two') is None
        state_events = [
            i for i, e in enumerate(alice.events) if getattr(e, 'current', None) is ClientState.RECONNECTING
        ]
        left_events = [i for i, e in enumerate(alice.events) if isinstance(e, RoomLeft)]
        assert state_events and max(state_events) < min(left_events)  # the state changed first

        await alice.forget()
        await clock.advance(ENOUGH)
        await alice.saw(RoomJoined, 2)

        assert {r.name for r in alice.client.rooms.joined} == {'one', 'two'}

    async def test_only_the_rooms_of_the_settings_are_joined_again_when_rejoining_is_off(
        self, start, mock_server, clock
    ):
        server, _ = mock_server
        alice = await start('alice', rooms=RoomsConfig(auto_join=('one',), rejoin_on_reconnect=False))
        await alice.saw(RoomJoined)
        await alice.client.rooms.join('two')
        await alice.forget()

        await drop(server, 'alice')
        await alice.saw(RoomLeft, 2)
        await clock.advance(ENOUGH)
        await alice.saw(RoomJoined)
        await let_the_loop_run(50)

        assert [r.name for r in alice.client.rooms.joined] == ['one']

    async def test_a_room_that_was_left_is_not_joined_again(self, start, mock_server, clock):
        server, _ = mock_server
        alice = await start('alice')
        await alice.client.rooms.join('one')
        await alice.client.rooms.join('two')
        await alice.client.rooms.leave('one')
        await alice.forget()

        await drop(server, 'alice')
        await alice.saw(RoomLeft)
        await clock.advance(ENOUGH)
        await alice.saw(RoomJoined)
        await let_the_loop_run(50)

        assert [r.name for r in alice.client.rooms.joined] == ['two']


class TestInterests:
    async def test_interests_are_told_to_the_server(self, start, mock_server):
        server, _ = mock_server
        alice = await start('alice')

        await alice.client.interests.add('jazz')
        await alice.client.interests.add_hated('polka')
        await eventually(lambda: server.find_user_by_name('alice').interests == {'jazz'})
        await eventually(lambda: server.find_user_by_name('alice').hated_interests == {'polka'})

        await alice.client.interests.remove('jazz')
        await eventually(lambda: server.find_user_by_name('alice').interests == set())

        assert alice.client.config.interests == InterestsConfig(frozenset(), frozenset({'polka'}))

        await alice.client.interests.remove_hated('polka')
        await eventually(lambda: server.find_user_by_name('alice').hated_interests == set())

    async def test_the_interests_of_the_settings_are_told_at_the_start(self, start, mock_server):
        server, _ = mock_server

        await start('alice', interests=InterestsConfig(frozenset({'jazz'}), frozenset({'polka'})))

        await eventually(lambda: server.find_user_by_name('alice').interests == {'jazz'})
        assert server.find_user_by_name('alice').hated_interests == {'polka'}

    async def test_the_interests_are_told_again_after_a_reconnect(self, start, mock_server, clock):
        server, _ = mock_server
        alice = await start('alice', interests=InterestsConfig(frozenset({'jazz'}), frozenset()))
        await eventually(lambda: server.find_user_by_name('alice').interests == {'jazz'})

        await drop(server, 'alice')
        await reconnected(alice, clock)

        await eventually(lambda: server.find_user_by_name('alice').interests == {'jazz'})

    async def test_the_interests_of_a_user_are_returned(self, start):
        await start('bob', interests=InterestsConfig(frozenset({'jazz', 'folk'}), frozenset({'polka'})))
        alice = await start('alice')
        await let_the_loop_run()

        async def bob_is_ready() -> bool:
            interests = await alice.client.users.get_interests('bob')
            return bool(interests.liked)

        async with asyncio.timeout(10):
            while not await bob_is_ready():
                await let_the_loop_run()

        interests = await alice.client.users.get_interests('bob')
        assert interests.username == 'bob'
        assert set(interests.liked) == {'jazz', 'folk'}
        assert interests.hated == ('polka',)
        assert UserInterestsReceived('bob', interests) in alice.of(UserInterestsReceived)

    async def test_recommendations_and_similar_users(self, start):
        await start('bob', interests=InterestsConfig(frozenset({'jazz', 'blues'}), frozenset()))
        alice = await start('alice', interests=InterestsConfig(frozenset({'jazz'}), frozenset()))
        await let_the_loop_run(50)

        recommendations = await alice.client.interests.recommendations()
        global_recommendations = await alice.client.interests.global_recommendations()
        item = await alice.client.interests.item_recommendations('jazz')
        similar = await alice.client.interests.similar_users()
        item_users = await alice.client.interests.similar_users('jazz')

        assert isinstance(recommendations.recommendations, tuple)
        assert {r.item for r in global_recommendations.recommendations} >= {'jazz'}
        assert isinstance(item.recommendations, tuple)
        assert isinstance(similar, tuple)
        assert {u.username for u in item_users} >= {'bob'}


class TestWithoutAConnection:
    """What the facades say while the client has no connection to the server

    The calls that need a room that was joined are not here: when the
    connection is gone the rooms are left, and they say so
    """

    async def reconnecting(self, start, mock_server, clock) -> Person:
        server, _ = mock_server
        await start('bob')
        alice = await start('alice')
        await drop(server, 'alice')
        await eventually(lambda: alice.client.state is ClientState.RECONNECTING)
        return alice

    async def test_every_request_to_the_server_fails_while_reconnecting(self, start, mock_server, clock):
        alice = await self.reconnecting(start, mock_server, clock)
        client = alice.client
        calls = {
            'users.get_status': lambda: client.users.get_status('bob'),
            'users.get_stats': lambda: client.users.get_stats('bob'),
            'users.get_address': lambda: client.users.get_address('bob'),
            'users.get_interests': lambda: client.users.get_interests('bob'),
            'users.give_privileges': lambda: client.users.give_privileges('bob', 1),
            'chat.send': lambda: client.chat.send('bob', 'hi'),
            'chat.send_many': lambda: client.chat.send_many(['bob'], 'hi'),
            'rooms.list': lambda: client.rooms.list(),
            'rooms.join': lambda: client.rooms.join('other'),
            'rooms.set_public_chat': lambda: client.rooms.set_public_chat(True),
            'rooms.add_member': lambda: client.rooms.add_member('lounge', 'bob'),
            'rooms.remove_member': lambda: client.rooms.remove_member('lounge', 'bob'),
            'rooms.add_operator': lambda: client.rooms.add_operator('lounge', 'bob'),
            'rooms.remove_operator': lambda: client.rooms.remove_operator('lounge', 'bob'),
            'rooms.drop_membership': lambda: client.rooms.drop_membership('lounge'),
            'rooms.drop_ownership': lambda: client.rooms.drop_ownership('lounge'),
            'rooms.set_private_room_invites': lambda: client.rooms.set_private_room_invites(True),
            'interests.recommendations': lambda: client.interests.recommendations(),
            'interests.global_recommendations': lambda: client.interests.global_recommendations(),
            'interests.item_recommendations': lambda: client.interests.item_recommendations('jazz'),
            'interests.similar_users': lambda: client.interests.similar_users(),
        }

        failures: dict[str, BaseException | None] = {}
        for name, call in calls.items():
            try:
                await call()  # type: ignore[operator]

            except NotConnectedError as exc:
                failures[name] = exc.__cause__

            except Exception as exc:
                failures[name] = exc

            else:
                failures[name] = None

        wrong = {name: why for name, why in failures.items() if not isinstance(why, ConnectionLost)}
        assert wrong == {}

    async def test_a_watch_is_possible_while_reconnecting(self, start, mock_server, clock):
        alice = await self.reconnecting(start, mock_server, clock)

        watch = await alice.client.users.watch('bob')
        await clock.advance(ENOUGH)
        await eventually(lambda: watch.snapshot() is not None and watch.snapshot().status is not None)

        await watch.cancel()

    async def test_a_request_that_loses_its_connection_while_it_waits_fails(self, start, mock_server):
        server, _ = mock_server
        await start('bob')
        alice = await start('alice')
        received: list[object] = []
        original = server.on_peer_message

        async def mute(message, peer):
            if isinstance(message, m.GetUserStats.Request):
                received.append(message)
                return

            await original(message, peer)

        server.on_peer_message = mute  # type: ignore[method-assign]
        asking = asyncio.ensure_future(alice.client.users.get_stats('bob'))
        await eventually(lambda: bool(received))

        await drop(server, 'alice')

        with pytest.raises(NotConnectedError):
            await asking

    async def test_a_message_that_is_not_sent_says_so(self, start, mock_server, clock):
        alice = await self.reconnecting(start, mock_server, clock)

        with pytest.raises(NotConnectedError):
            await alice.client.chat.send('bob', 'hi')

        await clock.advance(ENOUGH)
        await eventually(lambda: alice.client.state is ClientState.READY)
        await alice.client.chat.send('bob', 'hi')
