"""Following users and what the server tells about them"""

from datetime import UTC, datetime

import pytest

from aioslsk._core.users.registry import FollowReason
from aioslsk._model.config import UsersConfig
from aioslsk._model.enums import BlockFlag, UserStatus
from aioslsk._model.events import UserStatsUpdated, UserStatusChanged, UserUnwatched, UserWatched
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.primitives import UserStats
from tests.unit.core.users.helpers import INFO, Harness
from tests.waiting import let_the_loop_run

T = FollowReason.TRANSFER
STATS = UserStats(avg_speed=1000, uploads=5, shared_file_count=20, shared_folder_count=2)


@pytest.fixture
async def h(scope: TaskScope, clock: ManualClock) -> Harness:
    harness = Harness(scope, clock)
    harness.users.session_started(INFO)
    await let_the_loop_run()
    harness.link.sent.clear()
    harness.changes.clear()
    harness.events.clear()
    return harness


class TestFollowing:
    async def test_the_first_reason_adds_the_user(self, h: Harness):
        h.users.follow('alice', T)
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice')]
        assert h.users.is_followed('alice')
        assert h.users.status('alice') is None

    async def test_more_reasons_add_the_user_once(self, h: Harness):
        h.users.follow('alice', T)
        h.users.follow('alice', T)
        h.users.follow('alice', FollowReason.FRIEND)
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice')]

    async def test_the_last_reason_removes_the_user(self, h: Harness):
        h.users.follow('alice', T)
        h.users.follow('alice', T)
        await let_the_loop_run()
        h.users.unfollow('alice', T)
        assert h.users.is_followed('alice')

        h.users.unfollow('alice', T)

        assert not h.users.is_followed('alice')
        assert h.link.sent[-1] == m.RemoveUser.Request('alice')
        assert len(h.users) == 1  # only ourselves

    async def test_a_room_member_is_not_added_on_the_server(self, h: Harness):
        h.users.follow('alice', FollowReason.ROOM)
        await let_the_loop_run()

        assert h.link.sent == []
        assert h.users.is_followed('alice')

    async def test_a_room_member_that_becomes_a_friend_is_added_and_removed_again(self, h: Harness):
        h.users.follow('alice', FollowReason.ROOM)
        h.users.follow('alice', FollowReason.WATCH)
        await let_the_loop_run()
        assert h.link.sent == [m.AddUser.Request('alice')]

        h.users.unfollow('alice', FollowReason.WATCH)

        assert h.link.sent[-1] == m.RemoveUser.Request('alice')
        assert h.users.is_followed('alice')

    async def test_the_server_is_asked_once_for_reasons_that_need_it(self, h: Harness):
        h.users.follow('alice', FollowReason.WATCH)
        h.users.follow('alice', T)
        h.users.follow('alice', T)
        await let_the_loop_run()
        assert h.link.sent == [m.AddUser.Request('alice')]

        h.users.unfollow('alice', T)
        h.users.unfollow('alice', FollowReason.WATCH)
        assert h.link.sent == [m.AddUser.Request('alice')]  # one transfer is left

        h.users.unfollow('alice', T)
        assert h.link.sent[-1] == m.RemoveUser.Request('alice')
        assert 'alice' not in h.tracker

    async def test_a_reason_that_needs_the_server_ends_the_watch_only_with_the_last(self, h: Harness):
        h.users.follow('alice', FollowReason.ROOM)
        h.users.follow('alice', T)
        await let_the_loop_run()
        h.users.follow('alice', FollowReason.WATCH)

        h.users.unfollow('alice', T)
        assert 'alice' in h.tracker

        h.users.unfollow('alice', FollowReason.WATCH)
        assert 'alice' not in h.tracker
        assert h.users.is_followed('alice')

    async def test_giving_up_a_reason_that_is_not_held_is_logged(self, h: Harness, caplog: pytest.LogCaptureFixture):
        h.users.unfollow('alice', T)

        assert "alice is not followed" in caplog.text
        assert h.link.sent == []

    async def test_nothing_is_sent_without_a_session(self, scope: TaskScope, clock: ManualClock):
        h = Harness(scope, clock)
        h.users.follow('alice', T)
        await let_the_loop_run()

        assert h.link.sent == []

    async def test_the_users_are_added_again_when_a_session_starts(self, scope: TaskScope, clock: ManualClock):
        h = Harness(scope, clock)
        h.users.follow('alice', T)
        h.users.follow('bob', T)

        h.users.session_started(INFO)
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice'), m.AddUser.Request('bob'), m.AddUser.Request('me')]

    async def test_a_server_connection_that_is_gone_is_tolerated(self, h: Harness):
        h.link.fail = True

        h.users.follow('alice', T)
        await let_the_loop_run()

        assert h.users.is_followed('alice')

    async def test_ourselves_are_followed_for_the_session(self, h: Harness):
        assert h.users.is_followed('me')
        assert h.users.status('me') is UserStatus.ONLINE

        h.users.session_ended()

        assert not h.users.is_followed('me')


class TestFriends:
    async def test_the_friends_of_the_configuration_are_followed_when_the_session_starts(
        self, scope: TaskScope, clock: ManualClock
    ):
        h = Harness(scope, clock, UsersConfig(friends=frozenset({'alice', 'bob'})))

        h.users.session_started(INFO)
        await let_the_loop_run()

        assert h.users.is_followed('alice') and h.users.is_followed('bob')
        assert m.AddUser.Request('alice') in h.link.sent

    async def test_a_friend_that_is_added_is_followed_and_removed_again(self, h: Harness):
        h.config = UsersConfig(friends=frozenset({'alice'}))
        h.users.config_changed(None, None)  # type: ignore[arg-type]
        await let_the_loop_run()
        assert h.link.sent == [m.AddUser.Request('alice')]

        h.config = UsersConfig()
        h.users.config_changed(None, None)  # type: ignore[arg-type]

        assert not h.users.is_followed('alice')
        assert h.link.sent[-1] == m.RemoveUser.Request('alice')

    async def test_a_friend_that_changes_while_offline_is_followed_with_the_session(
        self, scope: TaskScope, clock: ManualClock
    ):
        h = Harness(scope, clock)
        h.config = UsersConfig(friends=frozenset({'alice'}))
        h.users.config_changed(None, None)  # type: ignore[arg-type]
        await let_the_loop_run()
        assert h.link.sent == []

        h.users.session_started(INFO)
        await let_the_loop_run()

        assert m.AddUser.Request('alice') in h.link.sent


class TestStatus:
    async def test_the_reply_to_the_request_sets_the_status(self, h: Harness):
        h.users.follow('alice', T)

        await h.receive(m.AddUser.Response('alice', True, UserStatus.ONLINE.value, STATS))

        assert h.users.status('alice') is UserStatus.ONLINE
        assert h.changes == [('alice', UserStatus.ONLINE, None)]
        assert UserStatusChanged('alice', None) in h.events

    async def test_an_update_changes_it(self, h: Harness):
        h.users.follow('alice', T)
        await h.receive(m.AddUser.Response('alice', True, UserStatus.ONLINE.value, STATS))

        await h.receive(m.GetUserStatus.Response('alice', UserStatus.OFFLINE.value, False))

        assert h.changes[-1] == ('alice', UserStatus.OFFLINE, UserStatus.ONLINE)
        assert UserStatusChanged('alice', UserStatus.ONLINE) in h.events

    async def test_the_same_status_is_not_a_change(self, h: Harness):
        h.users.follow('alice', T)
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.AWAY.value, False))

        await h.receive(m.GetUserStatus.Response('alice', UserStatus.AWAY.value, False))

        assert len(h.changes) == 1

    async def test_a_user_that_does_not_exist_is_offline(self, h: Harness):
        h.users.follow('alice', T)

        await h.receive(m.AddUser.Response('alice', False))

        assert h.users.status('alice') is UserStatus.OFFLINE

    async def test_a_user_that_is_not_followed_is_ignored(self, h: Harness):
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, False))

        assert h.changes == []
        assert h.users.status('alice') is None
        assert h.events == []

    async def test_a_status_that_is_not_known_is_ignored(self, h: Harness, caplog: pytest.LogCaptureFixture):
        h.users.follow('alice', T)

        await h.receive(m.GetUserStatus.Response('alice', 99, False))

        assert h.users.status('alice') is None
        assert "unknown status" in caplog.text

    async def test_the_end_of_the_session_forgets_the_statuses_without_events(self, h: Harness):
        h.users.follow('alice', T)
        h.users.follow('bob', T)
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, False))
        h.events.clear()
        h.changes.clear()

        h.users.session_ended()

        assert h.users.status('alice') is None
        assert ('alice', None, UserStatus.ONLINE) in h.changes
        assert not [event for event in h.events if isinstance(event, UserStatusChanged)]

    async def test_the_first_status_after_a_reconnect_has_no_previous(self, h: Harness):
        h.users.follow('alice', T)
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, False))
        h.users.session_ended()
        h.events.clear()

        h.users.session_started(INFO)
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, False))

        assert UserStatusChanged('alice', None) in h.events

    async def test_the_handlers_are_owned_by_the_users(self, h: Harness):
        owners = h.router.owners()

        for message in (
            m.AddUser.Response,
            m.GetUserStatus.Response,
            m.GetUserStats.Response,
            m.PrivilegedUsers.Response,
            m.AddPrivilegedUser.Response,
        ):
            assert owners[message] == 'users'


class TestStats:
    async def test_the_listener_hears_the_speed_of_every_user(self, h: Harness):
        speeds: list[tuple[str, int]] = []
        h.users.set_speed_listener(lambda username, speed: speeds.append((username, speed)))
        h.users.follow('alice', T)

        for name, speed in (('alice', 10), ('stranger', 20)):
            await h.receive(m.GetUserStats.Response(name, UserStats(speed, 1, 1, 1)))

        assert speeds == [('alice', 10), ('stranger', 20)]

    async def test_the_stats_of_a_followed_user_are_kept(self, h: Harness, clock: ManualClock):
        h.users.follow('alice', FollowReason.WATCH)

        await h.receive(m.GetUserStats.Response('alice', STATS))

        stats = h.users.snapshot('alice').stats  # type: ignore[union-attr]
        assert stats is not None
        assert (stats.avg_speed, stats.uploads, stats.shared_files, stats.shared_folders) == (1000, 5, 20, 2)
        assert stats.updated_at == datetime.fromtimestamp(clock.time(), UTC)
        assert UserStatsUpdated('alice') in h.events

    async def test_the_stats_of_other_users_are_ignored(self, h: Harness):
        await h.receive(m.GetUserStats.Response('alice', STATS))

        assert h.events == []

    async def test_the_reply_to_an_add_has_the_stats(self, h: Harness):
        h.users.follow('alice', T)

        await h.receive(m.AddUser.Response('alice', True, UserStatus.AWAY.value, STATS))

        assert h.users.snapshot('alice').stats is not None  # type: ignore[union-attr]


class TestSnapshot:
    async def test_it_has_what_is_known(self, h: Harness):
        h.config = UsersConfig(friends=frozenset({'alice'}), blocked={'alice': BlockFlag.SHARES})
        h.users.follow('alice', FollowReason.WATCH)
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.AWAY.value, True))

        snapshot = h.users.snapshot('alice')

        assert snapshot is not None
        assert snapshot.name == 'alice'
        assert snapshot.status is UserStatus.AWAY
        assert snapshot.status_updated_at is not None
        assert snapshot.privileged
        assert snapshot.friend
        assert snapshot.blocked is BlockFlag.SHARES
        assert snapshot.watched

    async def test_a_user_that_is_not_followed_has_none(self, h: Harness):
        assert h.users.snapshot('alice') is None

    async def test_nothing_is_known_without_a_session(self, h: Harness):
        h.users.follow('alice', FollowReason.WATCH)

        h.users.session_ended()

        assert h.users.snapshot('alice') is None
        assert h.users.is_followed('alice')

    async def test_the_followed_user_stays_followed_across_the_session(self, h: Harness):
        h.users.follow('alice', FollowReason.WATCH)
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, False))
        h.users.session_ended()

        h.users.session_started(INFO)

        snapshot = h.users.snapshot('alice')
        assert snapshot is not None
        assert snapshot.status is None
        assert snapshot.stats is None


class TestWatching:
    async def test_the_first_watch_and_the_last_unwatch_are_events(self, h: Harness):
        h.users.follow('alice', FollowReason.WATCH)
        h.users.follow('alice', FollowReason.WATCH)
        h.users.unfollow('alice', FollowReason.WATCH)
        h.users.unfollow('alice', FollowReason.WATCH)

        assert [e for e in h.events if isinstance(e, (UserWatched, UserUnwatched))] == [
            UserWatched('alice'),
            UserUnwatched('alice'),
        ]

    async def test_a_watch_that_is_followed_again_is_not_announced_again(self, h: Harness):
        h.users.follow('alice', FollowReason.WATCH, announce=False)
        h.users.unfollow('alice', FollowReason.WATCH)

        assert [e for e in h.events if isinstance(e, (UserWatched, UserUnwatched))] == [UserUnwatched('alice')]


class TestPrivileges:
    async def test_the_list_replaces_the_set(self, h: Harness):
        await h.receive(m.PrivilegedUsers.Response(['alice', 'bob']))
        assert h.users.is_privileged('alice') and h.users.is_privileged('bob')

        await h.receive(m.PrivilegedUsers.Response(['bob', 'carol']))

        assert not h.users.is_privileged('alice')
        assert h.users.is_privileged('bob') and h.users.is_privileged('carol')

    async def test_a_user_is_added(self, h: Harness):
        await h.receive(m.AddPrivilegedUser.Response('alice'))

        assert h.users.is_privileged('alice')

    async def test_the_status_reply_tells_it_too(self, h: Harness):
        await h.receive(m.GetUserStatus.Response('alice', UserStatus.ONLINE.value, True))

        assert h.users.is_privileged('alice')

    async def test_the_set_is_forgotten_with_the_session(self, h: Harness):
        await h.receive(m.PrivilegedUsers.Response(['alice']))

        h.users.session_ended()

        assert not h.users.is_privileged('alice')
