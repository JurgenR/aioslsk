"""Following users and what the server tells about them"""

import pytest

from aioslsk._core.session import SessionInfo
from aioslsk._core.users.registry import FollowReason, UserRegistry
from aioslsk._model.enums import UserStatus
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.types import CloseReason
from aioslsk.protocol import messages as m
from tests.unit.transport.helpers import FakeConnection

INFO = SessionInfo('me', 'hello', '127.0.0.1', None)
T = FollowReason.TRANSFER


class Link:
    def __init__(self) -> None:
        self.sent: list[object] = []
        self.fail: bool = False

    def send_nowait(self, *messages: object) -> None:
        if self.fail:
            raise ConnectionLost(CloseReason.EOF)
        self.sent.extend(messages)


class Harness:
    def __init__(self) -> None:
        self.link = Link()
        self.users = UserRegistry(self.link, strict=True)
        self.changes: list[tuple[str, UserStatus | None, UserStatus | None]] = []
        self.users.status_changed.connect(lambda *args: self.changes.append(args))
        self.router = Router(RequestRegistry(strict=True), strict=True)
        self.users.register_handlers(self.router)
        self.connection = FakeConnection()

    async def add_user(self, username: str, status: int | None, exists: bool = True) -> None:
        message = m.AddUser.Response(username, exists, status)
        await self.router.dispatch(message, self.connection)  # type: ignore[arg-type]

    async def status(self, username: str, status: int) -> None:
        message = m.GetUserStatus.Response(username, status, False)
        await self.router.dispatch(message, self.connection)  # type: ignore[arg-type]


@pytest.fixture
def h() -> Harness:
    harness = Harness()
    harness.users.session_started(INFO)
    return harness


class TestFollowing:
    def test_the_first_reason_adds_the_user(self, h: Harness):
        h.users.follow('alice', T)

        assert h.link.sent == [m.AddUser.Request('alice')]
        assert h.users.is_followed('alice')
        assert h.users.status('alice') is None

    def test_more_reasons_add_the_user_once(self, h: Harness):
        h.users.follow('alice', T)
        h.users.follow('alice', T)

        assert h.link.sent == [m.AddUser.Request('alice')]

    def test_the_last_reason_removes_the_user(self, h: Harness):
        h.users.follow('alice', T)
        h.users.follow('alice', T)
        h.users.unfollow('alice', T)
        assert h.users.is_followed('alice')

        h.users.unfollow('alice', T)

        assert not h.users.is_followed('alice')
        assert h.link.sent[-1] == m.RemoveUser.Request('alice')
        assert len(h.users) == 0

    def test_giving_up_a_reason_that_is_not_held_is_logged(self, h: Harness, caplog: pytest.LogCaptureFixture):
        h.users.unfollow('alice', T)

        assert "alice is not followed" in caplog.text
        assert h.link.sent == []

    def test_nothing_is_sent_without_a_session(self):
        h = Harness()
        h.users.follow('alice', T)

        assert h.link.sent == []

    def test_the_users_are_added_again_when_a_session_starts(self):
        h = Harness()
        h.users.follow('alice', T)
        h.users.follow('bob', T)

        h.users.session_started(INFO)

        assert h.link.sent == [m.AddUser.Request('alice'), m.AddUser.Request('bob')]

    def test_a_server_connection_that_is_gone_is_tolerated(self, h: Harness):
        h.link.fail = True

        h.users.follow('alice', T)

        assert h.users.is_followed('alice')


class TestStatus:
    async def test_the_reply_to_the_request_sets_the_status(self, h: Harness):
        h.users.follow('alice', T)

        await h.add_user('alice', UserStatus.ONLINE.value)

        assert h.users.status('alice') is UserStatus.ONLINE
        assert h.changes == [('alice', UserStatus.ONLINE, None)]

    async def test_an_update_changes_it(self, h: Harness):
        h.users.follow('alice', T)
        await h.add_user('alice', UserStatus.ONLINE.value)

        await h.status('alice', UserStatus.OFFLINE.value)

        assert h.changes[-1] == ('alice', UserStatus.OFFLINE, UserStatus.ONLINE)

    async def test_the_same_status_is_not_a_change(self, h: Harness):
        h.users.follow('alice', T)
        await h.status('alice', UserStatus.AWAY.value)

        await h.status('alice', UserStatus.AWAY.value)

        assert len(h.changes) == 1

    async def test_a_user_that_does_not_exist_is_offline(self, h: Harness):
        h.users.follow('alice', T)

        await h.add_user('alice', None, exists=False)

        assert h.users.status('alice') is UserStatus.OFFLINE

    async def test_a_user_that_is_not_followed_is_ignored(self, h: Harness):
        await h.status('alice', UserStatus.ONLINE.value)

        assert h.changes == []
        assert h.users.status('alice') is None

    async def test_a_status_that_is_not_known_is_ignored(self, h: Harness, caplog: pytest.LogCaptureFixture):
        h.users.follow('alice', T)

        await h.status('alice', 99)

        assert h.users.status('alice') is None
        assert "unknown status" in caplog.text

    async def test_the_end_of_the_session_forgets_the_statuses(self, h: Harness):
        h.users.follow('alice', T)
        h.users.follow('bob', T)
        await h.status('alice', UserStatus.ONLINE.value)

        h.users.session_ended()

        assert h.users.status('alice') is None
        assert h.changes[-1] == ('alice', None, UserStatus.ONLINE)
        assert len(h.changes) == 2  # bob had no status to lose

    def test_the_handlers_are_owned_by_the_users(self, h: Harness):
        assert h.router.owners()[m.AddUser.Response] == 'users'
        assert h.router.owners()[m.GetUserStatus.Response] == 'users'
