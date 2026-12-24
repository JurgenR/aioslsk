"""Our own account through real clients and the mock server

Time is the test's: the delay before a reconnect passes with
``clock.advance()``, the sockets are real
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta

import pytest

from aioslsk import ClientState, UserStatus
from aioslsk._util.clock import ManualClock
from aioslsk.errors import ClientStoppedError, NotConnectedError, RequestTimeoutError
from aioslsk.events import ConfigChanged, PrivilegesChanged, UserStatusChanged
from aioslsk.protocol import messages as m
from tests.e2e.mock.server import MockServer
from tests.e2e.test_client_social import ENOUGH, Person, drop, mock_server, reconnected, start
from tests.waiting import eventually

__all__ = ['mock_server', 'start']


def ignore(server: MockServer, monkeypatch: pytest.MonkeyPatch, message: type) -> list[object]:
    """Let the server not answer a message, returns what it got"""
    got: list[object] = []

    async def nothing(message: object, peer: object) -> None:
        got.append(message)
        await asyncio.sleep(0)

    nothing._require_user = True  # type: ignore[attr-defined]
    monkeypatch.setitem(server.MESSAGE_MAP, message, nothing)
    return got


class TestStatus:
    async def test_others_and_we_ourselves_see_it(self, start: Callable, mock_server: tuple[MockServer, int]):
        alice, bob = await start('alice'), await start('bob')
        await bob.client.users.watch('alice')

        for status, previous in ((UserStatus.AWAY, UserStatus.ONLINE), (UserStatus.ONLINE, UserStatus.AWAY)):
            await alice.forget()
            await bob.forget()
            await alice.client.session.set_status(status)

            assert alice.client.session.status is status
            await alice.saw(UserStatusChanged)
            await bob.saw(UserStatusChanged)
            for person in (alice, bob):
                assert person.of(UserStatusChanged) == [UserStatusChanged('alice', previous)]
                assert person.client.users.get('alice').status is status

    async def test_it_comes_back_after_a_reconnect_and_not_after_a_new_start(
        self, start: Callable, mock_server: tuple[MockServer, int], clock: ManualClock
    ):
        server, _ = mock_server
        alice = await start('alice')
        await alice.client.session.set_status(UserStatus.AWAY)
        await alice.saw(UserStatusChanged, 2)
        await alice.forget()
        await drop(server, 'alice')
        await reconnected(alice, clock)

        await eventually(lambda: server.find_peer_by_name('alice').user.status is UserStatus.AWAY)
        assert alice.client.users.get('alice').status is UserStatus.AWAY
        # Not online first
        assert alice.of(UserStatusChanged) == [UserStatusChanged('alice', None)]

        await alice.client.stop()
        assert alice.client.session.status is UserStatus.ONLINE
        with pytest.raises(ClientStoppedError):
            await alice.client.session.set_status(UserStatus.AWAY)

        await alice.client.start()
        await eventually(lambda: server.find_peer_by_name('alice').user.status is UserStatus.ONLINE)


class TestPassword:
    async def test_the_next_login_uses_the_new_one(
        self, start: Callable, mock_server: tuple[MockServer, int], clock: ManualClock
    ):
        server, _ = mock_server
        alice = await start('alice')

        await alice.client.session.change_password('better')

        assert alice.client.config.credentials.password == 'better'
        await alice.saw(ConfigChanged)
        assert not alice.of(ConfigChanged)[0].restart_required
        await drop(server, 'alice')
        await reconnected(alice, clock)
        await alice.client.stop()
        await alice.client.start()
        assert alice.client.state is ClientState.READY

    async def test_one_that_is_not_confirmed_is_not_used(
        self,
        start: Callable,
        mock_server: tuple[MockServer, int],
        clock: ManualClock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        server, _ = mock_server
        alice = await start('alice')
        got = ignore(server, monkeypatch, m.NewPassword.Request)

        changing = asyncio.ensure_future(alice.client.session.change_password('better'))
        await eventually(lambda: bool(got))
        await clock.advance(ENOUGH)

        with pytest.raises(RequestTimeoutError):
            await changing
        assert alice.client.config.credentials.password == 'secret'

        # The answer still comes, when nobody waits for it any more
        await server.find_peer_by_name('alice').send_message(m.NewPassword.Response('better'))
        await alice.saw(ConfigChanged)
        assert alice.client.config.credentials.password == 'better'

    async def test_an_answer_belongs_to_one_password(
        self,
        start: Callable,
        mock_server: tuple[MockServer, int],
        clock: ManualClock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        server, _ = mock_server
        alice = await start('alice')
        got = ignore(server, monkeypatch, m.NewPassword.Request)
        first = asyncio.ensure_future(alice.client.session.change_password('one'))
        second = asyncio.ensure_future(alice.client.session.change_password('two'))
        await eventually(lambda: len(got) == 2)

        await server.find_peer_by_name('alice').send_message(m.NewPassword.Response('two'))

        await second
        assert not first.done()
        await clock.advance(ENOUGH)
        with pytest.raises(RequestTimeoutError):
            await first
        assert alice.client.config.credentials.password == 'two'

    async def test_without_a_connection(self, start: Callable, mock_server: tuple[MockServer, int]):
        alice = await start('alice')
        await drop(mock_server[0], 'alice')
        await eventually(lambda: alice.client.state is ClientState.RECONNECTING)

        with pytest.raises(NotConnectedError):
            await alice.client.session.change_password('better')

        assert alice.client.config.credentials.password == 'secret'


class TestPrivileges:
    async def test_they_are_asked_for_after_the_login(self, start: Callable, mock_server: tuple[MockServer, int]):
        alice = await start('alice')
        await alice.saw(PrivilegesChanged)
        assert alice.of(PrivilegesChanged) == [PrivilegesChanged(timedelta(), None)]

        mock_server[0].find_peer_by_name('alice').user.privileges_time_left = 86_400

        assert await alice.client.session.check_privileges() == timedelta(days=1)
        await alice.saw(PrivilegesChanged, 2)
        assert alice.of(PrivilegesChanged)[1] == PrivilegesChanged(timedelta(days=1), timedelta())


class TestWhatTheServerTold:
    async def test_while_there_is_a_session(self, start: Callable, mock_server: tuple[MockServer, int]):
        server, _ = mock_server
        alice: Person = await start('alice')
        session = alice.client.session
        server.find_peer_by_name('alice').user.privileges_time_left = 100
        bob = await start('bob')

        assert bob.client.session.username == 'bob'
        await eventually(lambda: bob.client.session.privileged_users == {'alice'})
        await eventually(lambda: session.wishlist_interval == timedelta(seconds=server.settings.wishlist_interval))
        plain, obfuscated = session.listening_ports
        assert plain and obfuscated and plain != obfuscated

        await alice.client.stop()
        assert (session.username, session.privileged_users) == (None, frozenset())
        assert (session.wishlist_interval, session.listening_ports) == (None, (0, 0))
