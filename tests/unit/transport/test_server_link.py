"""The server link against a scripted server"""

import asyncio
import socket
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from aioslsk._model.config import Credentials, NetworkConfig
from aioslsk._model.errors import AuthenticationError
from aioslsk._transport import server_link
from aioslsk._transport.constants import SERVER_LOGIN_TIMEOUT, SERVER_PING_INTERVAL
from aioslsk._transport.decoder import Decoder
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.server_link import LoginResult, ServerLink
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol.messages import GetUserStatus, Login, Ping, WishlistInterval

from tests.waiting import eventually

from .fake_server import FakeServer
from .helpers import LOCALHOST

CREDENTIALS = Credentials('alice', 'secret')


def status(username: str = 'alice') -> GetUserStatus.Response:
    return GetUserStatus.Response(username=username, status=2, privileged=False)


class Setup:
    def __init__(self, server: FakeServer, link: ServerLink, router: Router, requests: RequestRegistry) -> None:
        self.server = server
        self.link = link
        self.router = router
        self.requests = requests
        self.closed: list[CloseReason] = []


@pytest_asyncio.fixture
async def server() -> AsyncIterator[FakeServer]:
    server = FakeServer()
    await server.start()
    yield server
    await server.stop()


@pytest_asyncio.fixture
async def setup(server: FakeServer, clock: ManualClock, scope: TaskScope, leaks) -> AsyncIterator[Setup]:
    requests = RequestRegistry(clock, strict=True)
    leaks.track('requests', requests)
    router = Router(requests, strict=True)
    decoder = Decoder()
    config = NetworkConfig(server_host=LOCALHOST, server_port=server.port)
    link = ServerLink(ConfigView.fixed(config), router, requests, decoder, scope.child('server'), clock)
    setup = Setup(server, link, router, requests)
    link.set_close_handler(setup.closed.append)
    yield setup
    await link.close()
    await decoder.close()


async def connect_and_login(setup: Setup) -> LoginResult:
    await setup.link.connect()
    return await setup.link.login(CREDENTIALS)


class TestLogin:
    async def test_login_reads_the_reply_directly(self, setup: Setup):
        result = await connect_and_login(setup)

        assert result == LoginResult(greeting='hello', ip='127.0.0.1', privileged=False)
        request = setup.server.received[0]
        assert isinstance(request, Login.Request)
        assert (request.username, request.password) == ('alice', 'secret')
        assert len(request.md5hash) == 32

    async def test_a_refused_login_says_why(self, setup: Setup):
        setup.server.login_reply = Login.Response(success=False, reason='INVALIDPASS')

        with pytest.raises(AuthenticationError) as info:
            await connect_and_login(setup)

        assert info.value.reason == 'INVALIDPASS'
        assert not setup.link.connected
        assert setup.closed == []  # the caller has the failure, listeners are not told

    async def test_the_server_closing_before_it_answers(self, setup: Setup):
        setup.server.drop_on_login = True

        with pytest.raises(ConnectionLost) as info:
            await connect_and_login(setup)

        assert info.value.reason is CloseReason.EOF
        assert setup.closed == []

    async def test_a_login_that_cannot_be_sent_leaves_the_link_free_to_connect(
        self, setup: Setup, monkeypatch: pytest.MonkeyPatch
    ):
        await setup.link.connect()
        connection = setup.link._connection
        assert connection is not None

        monkeypatch.setattr(connection, 'send', AsyncMock(side_effect=ConnectionLost(CloseReason.WRITE_ERROR)))

        with pytest.raises(ConnectionLost) as info:
            await setup.link.login(CREDENTIALS)
        assert info.value.reason is CloseReason.WRITE_ERROR

        await setup.link.connect()
        assert setup.link.connected

    async def test_a_server_that_never_answers(self, setup: Setup, clock: ManualClock):
        setup.server.login_reply = None
        await setup.link.connect()
        task = asyncio.create_task(setup.link.login(CREDENTIALS))
        await setup.server.received_of(Login.Request)  # it is waiting for the reply now
        await clock.settle()

        await clock.advance(SERVER_LOGIN_TIMEOUT)

        with pytest.raises(ConnectionLost) as info:
            await task
        assert info.value.reason is CloseReason.TIMEOUT

    async def test_nothing_is_listening(self, clock: ManualClock, scope: TaskScope):
        config = NetworkConfig(server_host=LOCALHOST, server_port=1)  # nothing listens on port 1
        requests = RequestRegistry(clock, strict=True)
        link = ServerLink(
            ConfigView.fixed(config), Router(requests, strict=True), requests, Decoder(), scope.child('server'), clock
        )

        with pytest.raises(ConnectionLost) as info:
            await link.connect()

        assert info.value.reason is CloseReason.CONNECT_FAILED

    async def test_using_the_link_before_connecting(self, setup: Setup):
        with pytest.raises(ConnectionLost):
            setup.link.send_nowait(Ping.Request())

    async def test_local_ip_and_generation(self, setup: Setup):
        await connect_and_login(setup)

        assert setup.link.local_ip == LOCALHOST
        assert setup.link.generation == setup.requests.generation


class TestReading:
    async def test_what_the_server_sends_after_the_login_waits_for_the_reader(self, setup: Setup, clock: ManualClock):
        seen = []
        setup.router.register(WishlistInterval.Response, lambda m, c: seen.append(m.interval), owner='search')
        await setup.link.connect()
        setup.server.login_reply = None
        # The reply and a message that follows it arrive together
        setup.server.reactions.append(
            lambda server, message: (
                server.send(
                    Login.Response(success=True, greeting='', ip='127.0.0.1', md5hash='', privileged=False),
                    WishlistInterval.Response(interval=600),
                )
                if isinstance(message, Login.Request)
                else None
            )
        )
        await setup.link.login(CREDENTIALS)
        await eventually(lambda: setup.link._connection._reader._buffer)  # arrived, and nobody reads it
        assert seen == []

        setup.link.start_reading()
        await eventually(lambda: seen)

        assert seen == [600]

    async def test_replies_wake_the_requests_that_wait_for_them(self, setup: Setup, clock: ManualClock):
        await connect_and_login(setup)
        setup.link.start_reading()

        async with setup.requests.expect(GetUserStatus.Response, key='bob') as expectation:
            setup.server.send(status('bob'))

            assert (await expectation.wait(5)).username == 'bob'

    async def test_the_server_closing_fails_the_requests_at_once(self, setup: Setup, clock: ManualClock):
        await connect_and_login(setup)
        setup.link.start_reading()

        async with setup.requests.expect(GetUserStatus.Response, key='bob') as expectation:
            waiting = asyncio.create_task(expectation.wait(600))
            await clock.settle()

            setup.server.drop()

            with pytest.raises(ConnectionLost) as info:
                await waiting  # no timeout had to pass

            assert info.value.reason is CloseReason.EOF

        await eventually(lambda: setup.closed)
        assert setup.closed == [CloseReason.EOF]
        assert not setup.link.connected

    async def test_closing_on_request(self, setup: Setup):
        await connect_and_login(setup)
        setup.link.start_reading()

        await setup.link.close()
        await setup.link.close()

        assert setup.closed == [CloseReason.REQUESTED]
        assert len(setup.requests) == 0

    async def test_closing_before_reading_started_tells_nobody(self, setup: Setup):
        await connect_and_login(setup)

        await setup.link.close()

        assert setup.closed == []

    async def test_connecting_again_after_the_connection_ended(self, setup: Setup):
        await connect_and_login(setup)
        setup.link.start_reading()
        first = setup.link.generation
        await setup.link.close()

        await connect_and_login(setup)

        assert setup.link.generation == first + 1
        assert setup.link.connected

    async def test_connecting_again_after_a_connect_that_was_never_read_from(self, setup: Setup):
        """The reader of an earlier connection must not be taken for this one's"""
        await connect_and_login(setup)
        setup.link.start_reading()
        await setup.link.close()
        await setup.link.connect()  # logged in never: only connected

        await setup.link.close()

        assert not setup.link.connected
        await setup.link.connect()
        assert setup.link.connected

    async def test_connecting_again_after_the_server_dropped_us_twice(self, setup: Setup):
        for _ in range(3):
            await connect_and_login(setup)
            setup.link.start_reading()
            setup.server.drop()
            await eventually(lambda: not setup.link.connected)
            await setup.link.close()

        await connect_and_login(setup)
        assert setup.link.connected

    async def test_connecting_twice_is_a_mistake(self, setup: Setup):
        await setup.link.connect()

        with pytest.raises(RuntimeError):
            await setup.link.connect()


class TestKeepalive:
    async def test_the_operating_system_checks_the_connection(self, setup: Setup):
        await connect_and_login(setup)
        sock = setup.link._require()._writer.get_extra_info('socket')

        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        for name, value in server_link.KEEPALIVE_OPTIONS:
            if hasattr(socket, name):
                assert sock.getsockopt(socket.IPPROTO_TCP, getattr(socket, name)) == value

        await setup.link.close()

    async def test_an_option_that_cannot_be_set_does_not_matter(self):
        class Refusing:
            def setsockopt(self, *args: object) -> None:
                raise OSError("no")

        server_link.enable_keepalive(Refusing())  # type: ignore[arg-type]

    async def test_a_ping_goes_out_every_interval(self, setup: Setup, clock: ManualClock):
        await connect_and_login(setup)
        setup.link.start_reading()
        await clock.settle()

        await clock.advance(SERVER_PING_INTERVAL)
        await setup.server.received_of(Ping.Request, 1)
        setup.server.send(Ping.Response())
        await clock.settle()
        await clock.advance(SERVER_PING_INTERVAL)
        await setup.server.received_of(Ping.Request, 2)

    async def test_no_ping_after_closing(self, setup: Setup, clock: ManualClock):
        await connect_and_login(setup)
        setup.link.start_reading()
        await clock.settle()
        await setup.link.close()

        await clock.advance(SERVER_PING_INTERVAL * 2)

        assert [m for m in setup.server.received if isinstance(m, Ping.Request)] == []
        assert clock.pending_timers == 0
