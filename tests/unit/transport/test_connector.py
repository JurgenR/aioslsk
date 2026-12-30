from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio

from aioslsk._model.config import Credentials, LimitsConfig, NetworkConfig
from aioslsk._model.enums import PeerConnectMode
from aioslsk._model.errors import PeerError
from aioslsk._transport import connector as connector_module
from aioslsk._transport.connection import FileConnection, MessageConnection
from aioslsk._transport.connector import IncomingPeer, PeerConnector, Streams, select_port
from aioslsk._transport.constants import (
    PEER_INDIRECT_CONNECT_TIMEOUT,
    PEER_LATE_CONNECT_TIMEOUT,
    PEER_UNUSED_TIMEOUT,
    SERVER_REQUEST_TIMEOUT,
)
from aioslsk._transport.decoder import Decoder
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.limits import RateLimits
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.server_requests import ServerRequests
from aioslsk._transport.types import CloseReason, Endpoint, PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import ScopeClosedError, TaskScope
from aioslsk._util.tickets import TicketGenerator
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from tests.waiting import eventually, let_the_loop_run

from .helpers import LOCALHOST, FakeConnection, socket_pair


@dataclass
class FakeLink:
    requests: RequestRegistry
    scope: TaskScope
    sent: list[object] = field(default_factory=list)
    lost: bool = False
    generation: int = 0

    def __post_init__(self) -> None:
        self.asker = ServerRequests(self, self.requests, self.scope)

    def send_nowait(self, message: object) -> None:
        if self.lost:
            raise ConnectionLost(CloseReason.EOF, "gone")
        self.sent.append(message)

    async def request(self, message: object, reply_type: type, **options: Any) -> Any:
        return await self.asker.request(message, reply_type, **options)  # type: ignore[arg-type]

    def sent_of(self, kind: type) -> list:
        return [message for message in self.sent if isinstance(message, kind)]


@dataclass
class Setup:
    connector: PeerConnector
    link: FakeLink
    requests: RequestRegistry
    scope: TaskScope
    clock: ManualClock
    incoming: list[IncomingPeer] = field(default_factory=list)


@pytest_asyncio.fixture
async def make(scope: TaskScope, clock: ManualClock) -> AsyncIterator[Callable[..., Setup]]:
    decoders: list[Decoder] = []

    def build(own_scope: TaskScope | None = None, **network: object) -> Setup:
        network.setdefault('connect_mode', PeerConnectMode.FALLBACK)
        config = ConfigView.fixed(NetworkConfig(**network))  # type: ignore[arg-type]
        requests = RequestRegistry(clock, strict=True)
        link = FakeLink(requests, own_scope if own_scope is not None else scope)
        decoder = Decoder()
        decoders.append(decoder)
        connector = PeerConnector(
            config,
            ConfigView.fixed(Credentials('me', 'secret')),
            link,  # type: ignore[arg-type]
            requests,
            RateLimits(ConfigView.fixed(LimitsConfig()), clock),
            TicketGenerator(),
            decoder,
            own_scope if own_scope is not None else scope,
            clock,
        )
        setup = Setup(connector, link, requests, own_scope if own_scope is not None else scope, clock)
        for kind in PeerKind:
            connector.set_acceptor(kind, setup.incoming.append)
        return setup

    yield build

    for decoder in decoders:
        await decoder.close()


@pytest.mark.parametrize(
    'port, obfuscated_port, prefer, expected',
    [
        (1000, 1001, False, Endpoint('', 1000, False)),
        (1000, 1001, True, Endpoint('', 1001, True)),
        (1000, 0, True, Endpoint('', 1000, False)),
        (1000, None, True, Endpoint('', 1000, False)),
        (0, 1001, False, Endpoint('', 1001, True)),
        (None, 1001, False, Endpoint('', 1001, True)),
        (0, 0, False, None),
        (None, None, True, None),
    ],
)
def test_select_port(port, obfuscated_port, prefer, expected):
    assert select_port(port, obfuscated_port, prefer_obfuscated=prefer) == expected


async def unused_port() -> int:
    server = await asyncio.start_server(lambda r, w: None, LOCALHOST, 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    return port


class TestAccept:
    async def test_a_peer_init_goes_to_the_acceptor_of_its_kind(self, make: Callable[..., Setup]):
        setup = make()
        async with socket_pair() as (_, server):
            await setup.connector.accept(
                Streams(server.reader, server.writer, False), m.PeerInit.Request('alice', 'P', 5)
            )

            assert [(i.username, i.kind, i.ticket, i.indirect) for i in setup.incoming] == [
                ('alice', PeerKind.PEER, 5, False)
            ]
            assert isinstance(setup.incoming[0].connection, MessageConnection)
            await setup.incoming[0].connection.close()

    async def test_file_connections_are_file_connections(self, make: Callable[..., Setup]):
        setup = make()
        async with socket_pair() as (_, server):
            await setup.connector.accept(
                Streams(server.reader, server.writer, True), m.PeerInit.Request('alice', 'F', 5)
            )

            assert isinstance(setup.incoming[0].connection, FileConnection)
            await setup.incoming[0].connection.close()

    async def test_an_unknown_type_is_closed(self, make: Callable[..., Setup]):
        setup = make()
        async with socket_pair() as (client, server):
            await setup.connector.accept(
                Streams(server.reader, server.writer, False), m.PeerInit.Request('alice', 'X', 5)
            )

            assert setup.incoming == []
            assert await asyncio.wait_for(client.reader.read(), 5) == b''

    async def test_a_kind_without_acceptor_is_closed(self, make: Callable[..., Setup]):
        setup = make()
        setup.connector._acceptors.clear()
        async with socket_pair() as (client, server):
            await setup.connector.accept(
                Streams(server.reader, server.writer, False), m.PeerInit.Request('alice', 'P', 5)
            )

            assert await asyncio.wait_for(client.reader.read(), 5) == b''

    async def test_a_failing_acceptor_closes_the_connection(self, make: Callable[..., Setup]):
        setup = make()

        def refuse(incoming: IncomingPeer) -> None:
            raise RuntimeError("no")

        setup.connector.set_acceptor(PeerKind.PEER, refuse)
        async with socket_pair() as (client, server):
            with pytest.raises(RuntimeError):  # a strict scope shows it
                await setup.connector.accept(
                    Streams(server.reader, server.writer, False), m.PeerInit.Request('alice', 'P', 5)
                )

            assert await asyncio.wait_for(client.reader.read(), 5) == b''

    async def test_an_unknown_pierce_firewall_ticket_is_closed(self, make: Callable[..., Setup]):
        setup = make()
        async with socket_pair() as (client, server):
            await setup.connector.accept(Streams(server.reader, server.writer, False), m.PeerPierceFirewall.Request(99))

            assert await asyncio.wait_for(client.reader.read(), 5) == b''


class TestIndirect:
    async def connect(self, setup: Setup, kind: PeerKind = PeerKind.PEER) -> asyncio.Task:
        task = asyncio.ensure_future(
            setup.connector.connect('bob', kind, address=Endpoint(LOCALHOST, await unused_port()))
        )
        await eventually(lambda: setup.link.sent_of(m.ConnectToPeer.Request))
        return task

    async def test_the_peer_connects_to_us(self, make: Callable[..., Setup]):
        setup = make()
        task = await self.connect(setup)
        request = setup.link.sent_of(m.ConnectToPeer.Request)[0]
        assert (request.username, request.typ) == ('bob', 'P')

        async with socket_pair() as (_, server):
            await setup.connector.accept(
                Streams(server.reader, server.writer, False), m.PeerPierceFirewall.Request(request.ticket)
            )
            connection = await task

            assert isinstance(connection, MessageConnection)
            assert connection.username == 'bob'
            await connection.close()
        assert len(setup.connector) == 0

    async def test_the_server_says_it_cannot_be_done(self, make: Callable[..., Setup]):
        setup = make()
        task = await self.connect(setup)
        request = setup.link.sent_of(m.ConnectToPeer.Request)[0]

        setup.requests.resolve(m.CannotConnect.Response(request.ticket), FakeConnection())  # type: ignore[arg-type]

        with pytest.raises(PeerError) as info:
            await task
        assert 'cannot be reached' in str(info.value.__cause__)
        assert len(setup.requests) == 0
        assert len(setup.connector) == 0

    async def test_it_takes_too_long(self, make: Callable[..., Setup]):
        setup = make()
        task = await self.connect(setup)
        await setup.clock.settle()

        await setup.clock.advance(PEER_INDIRECT_CONNECT_TIMEOUT)

        with pytest.raises(PeerError) as info:
            await task
        assert 'timed out' in str(info.value.__cause__)
        assert len(setup.requests) == 0
        assert len(setup.connector) == 0

    async def test_the_server_connection_goes_away(self, make: Callable[..., Setup]):
        setup = make()
        task = await self.connect(setup)

        setup.requests.fail_server(0, ConnectionLost(CloseReason.EOF, "gone"))

        with pytest.raises(PeerError):
            await task
        assert len(setup.requests) == 0

    async def test_the_server_is_not_there(self, make: Callable[..., Setup]):
        setup = make()
        setup.link.lost = True

        with pytest.raises(PeerError) as info:
            await setup.connector.connect('bob', PeerKind.PEER, address=Endpoint(LOCALHOST, await unused_port()))
        assert 'not connected' in str(info.value.__cause__)

    async def test_a_connection_that_arrives_after_the_caller_left_is_closed(self, make: Callable[..., Setup]):
        setup = make()
        task = await self.connect(setup)
        request = setup.link.sent_of(m.ConnectToPeer.Request)[0]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        async with socket_pair() as (client, server):
            await setup.connector.accept(
                Streams(server.reader, server.writer, False), m.PeerPierceFirewall.Request(request.ticket)
            )

            assert await asyncio.wait_for(client.reader.read(), 5) == b''
        assert len(setup.connector) == 0


class TestDistributed:
    async def test_the_two_ways_are_not_raced(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        async with listening() as (port, accepted):
            conn = await setup.connector.connect('bob', PeerKind.DISTRIBUTED, address=Endpoint(LOCALHOST, port))
            await eventually(lambda: accepted)

            assert setup.link.sent_of(m.ConnectToPeer.Request) == []
            await conn.close()

    async def test_the_server_is_asked_when_the_direct_connection_fails(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        task = asyncio.ensure_future(
            setup.connector.connect('bob', PeerKind.DISTRIBUTED, address=Endpoint(LOCALHOST, await unused_port()))
        )
        await eventually(lambda: setup.link.sent_of(m.ConnectToPeer.Request))
        request = setup.link.sent_of(m.ConnectToPeer.Request)[0]
        assert request.typ == 'D'

        async with socket_pair() as (ours, _):
            await setup.connector.accept(
                Streams(ours.reader, ours.writer, False), m.PeerPierceFirewall.Request(request.ticket)
            )
            conn = await task
            assert (conn.username, conn.kind) == ('bob', Channel.DISTRIBUTED)
            await conn.close()


@asynccontextmanager
async def listening() -> AsyncIterator[tuple[int, list[asyncio.StreamWriter]]]:
    accepted: list[asyncio.StreamWriter] = []
    server = await asyncio.start_server(lambda reader, writer: accepted.append(writer), LOCALHOST, 0)
    try:
        yield server.sockets[0].getsockname()[1], accepted

    finally:
        for writer in accepted:
            writer.close()

        server.close()
        await server.wait_closed()


class TestRace:
    async def test_every_way_failing_is_a_peer_error(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        task = asyncio.ensure_future(
            setup.connector.connect('bob', PeerKind.PEER, address=Endpoint(LOCALHOST, await unused_port()))
        )
        await eventually(lambda: setup.link.sent_of(m.ConnectToPeer.Request))
        request = setup.link.sent_of(m.ConnectToPeer.Request)[0]

        setup.requests.resolve(m.CannotConnect.Response(request.ticket), FakeConnection())  # type: ignore[arg-type]

        with pytest.raises(PeerError):
            await task
        assert len(setup.requests) == 0
        assert len(setup.connector) == 0

    async def test_a_file_connection_does_not_keep_the_other_attempt(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        async with listening() as (port, _):
            connection = await setup.connector.connect('bob', PeerKind.FILE, address=Endpoint(LOCALHOST, port))

            assert isinstance(connection, FileConnection)
            assert len(setup.connector) == 0
            assert len(setup.requests) == 0
            await connection.close()

    async def test_the_peer_connects_after_the_direct_connection_was_made(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        async with listening() as (port, _), socket_pair() as (ours, _):
            connection = await setup.connector.connect('bob', PeerKind.PEER, address=Endpoint(LOCALHOST, port))
            ticket = setup.link.sent_of(m.ConnectToPeer.Request)[0].ticket

            await setup.connector.accept(Streams(ours.reader, ours.writer, False), m.PeerPierceFirewall.Request(ticket))
            await eventually(lambda: setup.incoming)

            late = setup.incoming[0]
            assert (late.username, late.kind, late.indirect) == ('bob', PeerKind.PEER, False)
            assert late.connection is not connection
            assert not late.connection.closed.done()  # type: ignore[union-attr]
            assert not connection.closed.done()  # type: ignore[union-attr]
            assert len(setup.connector) == 0
            assert len(setup.requests) == 0
            await late.connection.close()
            await connection.close()

    async def test_the_peer_does_not_connect_in_time(self, make: Callable[..., Setup], clock: ManualClock):
        setup = make(connect_mode=PeerConnectMode.RACE)
        async with listening() as (port, _):
            connection = await setup.connector.connect('bob', PeerKind.PEER, address=Endpoint(LOCALHOST, port))

            await clock.advance(PEER_LATE_CONNECT_TIMEOUT - 1)
            assert len(setup.connector) == 1

            await clock.advance(1)
            await eventually(lambda: len(setup.scope) == 0)
            assert len(setup.connector) == 0
            assert len(setup.requests) == 0
            assert setup.incoming == []
            await connection.close()

    async def test_the_scope_closes_while_the_peer_may_still_connect(self, make: Callable[..., Setup], clock):
        scope = TaskScope('race-test', strict=True, clock=clock)
        setup = make(own_scope=scope, connect_mode=PeerConnectMode.RACE)
        async with listening() as (port, _):
            connection = await setup.connector.connect('bob', PeerKind.PEER, address=Endpoint(LOCALHOST, port))
            await connection.close()

            await scope.close(5)

            assert len(setup.connector) == 0
            assert setup.incoming == []
            await eventually(lambda: clock.pending_timers == 0)

    async def test_only_peer_connections_are_closed_early_when_unused(self, make: Callable[..., Setup], clock):
        setup = make()
        async with listening() as (port, _):
            address = Endpoint(LOCALHOST, port)
            peer = await setup.connector.connect('bob', PeerKind.PEER, address=address)
            distributed = await setup.connector.connect('bob', PeerKind.DISTRIBUTED, address=address)

            await clock.advance(PEER_UNUSED_TIMEOUT)

            assert isinstance(peer, MessageConnection) and isinstance(distributed, MessageConnection)
            assert peer.close_reason is CloseReason.TIMEOUT
            assert distributed.close_reason is None
            await peer.close()
            await distributed.close()


class Attempts:
    """Stands in for the two ways of connecting, each one is steered by the test"""

    def __init__(self, setup: Setup, decoder_holder: list[Decoder]) -> None:
        self.setup = setup
        self.made: list[MessageConnection] = []
        self.pairs: list[tuple[Streams, Streams]] = []
        self.decoder_holder = decoder_holder

    async def connection(self, stack: AsyncExitStack) -> MessageConnection:
        ours, theirs = await stack.enter_async_context(socket_pair())
        connection = self.setup.connector._make_connection(
            PeerKind.PEER, 'bob', Streams(ours.reader, ours.writer, False), 'outgoing'
        )
        assert isinstance(connection, MessageConnection)
        self.made.append(connection)
        self.pairs.append((ours, theirs))
        return connection

    def closing(self, connection: MessageConnection) -> bool:
        return connection.closed.done()


class TestRaceOwnership:
    """A connection that an attempt makes is delivered or closed, whatever happens"""

    @pytest.mark.parametrize('kind', [PeerKind.PEER, PeerKind.FILE])
    async def test_both_attempts_succeed(self, make: Callable[..., Setup], kind: PeerKind):
        """The direct one wins, a peer (P) may be using the other one"""
        setup = make(connect_mode=PeerConnectMode.RACE)
        async with AsyncExitStack() as stack:
            attempts = Attempts(setup, [])
            first, second = await attempts.connection(stack), await attempts.connection(stack)

            async def direct(*args: object) -> MessageConnection:
                return first

            async def indirect(*args: object) -> MessageConnection:
                return second

            setup.connector._direct = direct  # type: ignore[method-assign]
            setup.connector._indirect = indirect  # type: ignore[method-assign]

            winner = await setup.connector.connect('bob', kind)
            await let_the_loop_run()

            assert winner is first
            assert not first.closed.done()
            assert second.closed.done() is (kind is PeerKind.FILE)
            assert [late.connection for late in setup.incoming] == ([second] if kind is PeerKind.PEER else [])
            await first.close()
            await second.close()

    async def test_the_indirect_connection_wins_before_the_direct_one_is_made(self, make: Callable[..., Setup]):
        """The peer did not hear from the direct one, so it cannot be using it"""
        setup = make(connect_mode=PeerConnectMode.RACE)
        cancelled = asyncio.Event()
        async with AsyncExitStack() as stack:
            attempts = Attempts(setup, [])
            made = await attempts.connection(stack)

            async def direct(*args: object) -> MessageConnection:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
                raise AssertionError

            async def indirect(*args: object) -> MessageConnection:
                return made

            setup.connector._direct = direct  # type: ignore[method-assign]
            setup.connector._indirect = indirect  # type: ignore[method-assign]

            assert await setup.connector.connect('bob', PeerKind.PEER) is made

            assert cancelled.is_set()
            assert len(setup.scope) == 0
            assert setup.incoming == []
            await made.close()

    async def test_cancelled_while_the_losing_attempt_cleans_up(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        hold = asyncio.Event()
        async with AsyncExitStack() as stack:
            attempts = Attempts(setup, [])
            winner = await attempts.connection(stack)

            async def direct(*args: object) -> MessageConnection:
                return winner

            async def indirect(*args: object) -> MessageConnection:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await hold.wait()  # taking its time to clean up
                    raise
                raise AssertionError

            setup.connector._direct = direct  # type: ignore[method-assign]
            setup.connector._indirect = indirect  # type: ignore[method-assign]
            task = asyncio.ensure_future(setup.connector.connect('bob', PeerKind.FILE))
            await let_the_loop_run()  # the direct attempt won, the other one is cleaning up
            assert not task.done()

            task.cancel()
            hold.set()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert winner.closed.done()

    async def test_a_loser_that_finishes_a_connection_after_the_caller_left(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        hold = asyncio.Event()
        async with AsyncExitStack() as stack:
            attempts = Attempts(setup, [])
            winner, late = await attempts.connection(stack), await attempts.connection(stack)

            async def direct(*args: object) -> MessageConnection:
                return winner

            async def indirect(*args: object) -> MessageConnection:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    while not hold.is_set():  # cancelled again: it is too late to stop
                        try:
                            await hold.wait()
                        except asyncio.CancelledError:
                            continue
                    return late  # the connection arrived while it was being cancelled
                raise AssertionError

            setup.connector._direct = direct  # type: ignore[method-assign]
            setup.connector._indirect = indirect  # type: ignore[method-assign]
            task = asyncio.ensure_future(setup.connector.connect('bob', PeerKind.FILE))
            await let_the_loop_run()

            task.cancel()
            hold.set()
            with pytest.raises(asyncio.CancelledError):
                await task

            await eventually(lambda: late.closed.done())
            assert winner.closed.done()

    async def test_the_caller_cancelled_while_both_attempts_are_running(self, make: Callable[..., Setup]):
        setup = make(connect_mode=PeerConnectMode.RACE)
        async with AsyncExitStack() as stack:
            attempts = Attempts(setup, [])
            made = await attempts.connection(stack)
            started = asyncio.Event()

            async def direct(*args: object) -> MessageConnection:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return made  # whatever finishes during the cancel is closed
                raise AssertionError

            async def indirect(*args: object) -> MessageConnection:
                await asyncio.Event().wait()
                raise AssertionError

            setup.connector._direct = direct  # type: ignore[method-assign]
            setup.connector._indirect = indirect  # type: ignore[method-assign]
            task = asyncio.ensure_future(setup.connector.connect('bob', PeerKind.PEER))
            await started.wait()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            await eventually(lambda: made.closed.done())
            await eventually(lambda: len(setup.scope) == 0)

    async def test_an_unexpected_error_in_one_attempt_closes_the_other_one(self, clock: ManualClock, make):
        scope = TaskScope('race-test', strict=False, clock=clock)  # a failing attempt is expected here
        setup = make(own_scope=scope, connect_mode=PeerConnectMode.RACE)
        try:
            async with AsyncExitStack() as stack:
                attempts = Attempts(setup, [])
                good = await attempts.connection(stack)

                async def direct(*args: object) -> MessageConnection:
                    raise RuntimeError("a bug")

                async def indirect(*args: object) -> MessageConnection:
                    return good

                setup.connector._direct = direct  # type: ignore[method-assign]
                setup.connector._indirect = indirect  # type: ignore[method-assign]

                with pytest.raises(RuntimeError):
                    await setup.connector.connect('bob', PeerKind.PEER)

                await eventually(lambda: good.closed.done())
        finally:
            await scope.close(5)

    async def test_the_scope_closing_before_the_second_attempt_starts(self, clock: ManualClock, make):
        scope = TaskScope('race-test', strict=False, clock=clock)
        setup = make(own_scope=scope, connect_mode=PeerConnectMode.RACE)
        spawned = []
        real_spawn = scope.spawn

        def spawn_once(coro, **kwargs):
            if spawned:
                coro.close()
                raise ScopeClosedError("closing")
            task = real_spawn(coro, **kwargs)
            spawned.append(task)
            return task

        scope.spawn = spawn_once  # type: ignore[method-assign]
        try:
            with pytest.raises(ScopeClosedError):
                await setup.connector.connect('bob', PeerKind.PEER, address=Endpoint(LOCALHOST, 1))

            await eventually(lambda: spawned[0].done())
        finally:
            await scope.close(5)


class TestAddress:
    """Callers that want the address of the same user share one request"""

    @staticmethod
    def reply(username: str = 'bob', port: int = 5000) -> m.GetPeerAddress.Response:
        return m.GetPeerAddress.Response(username, LOCALHOST, port)

    async def test_concurrent_lookups_send_one_request(self, make: Callable[..., Setup]):
        setup = make()
        first = asyncio.ensure_future(setup.connector._find('bob'))
        second = asyncio.ensure_future(setup.connector._find('bob'))
        await eventually(lambda: setup.link.sent_of(m.GetPeerAddress.Request))
        await let_the_loop_run()

        setup.requests.resolve(self.reply(), FakeConnection())  # type: ignore[arg-type]

        assert await first == await second == Endpoint(LOCALHOST, 5000, False)
        assert len(setup.link.sent_of(m.GetPeerAddress.Request)) == 1
        assert len(setup.connector) == 0
        assert len(setup.requests) == 0

    async def test_other_users_have_their_own_request(self, make: Callable[..., Setup]):
        setup = make()
        tasks = [asyncio.ensure_future(setup.connector._find(name)) for name in ('bob', 'carol')]

        await eventually(lambda: len(setup.link.sent_of(m.GetPeerAddress.Request)) == 2)
        for name in ('bob', 'carol'):
            setup.requests.resolve(self.reply(name), FakeConnection(generation=0))  # type: ignore[arg-type]

        await asyncio.gather(*tasks)

    async def test_nothing_is_shared_across_server_connections(self, make: Callable[..., Setup]):
        setup = make()
        first = asyncio.ensure_future(setup.connector._find('bob'))
        await eventually(lambda: setup.link.sent_of(m.GetPeerAddress.Request))

        setup.link.generation = setup.requests.begin_session()
        second = asyncio.ensure_future(setup.connector._find('bob'))
        await eventually(lambda: len(setup.link.sent_of(m.GetPeerAddress.Request)) == 2)

        setup.requests.resolve(self.reply(), FakeConnection(generation=0))  # type: ignore[arg-type]
        await first
        assert not second.done()
        setup.requests.resolve(self.reply(port=6000), FakeConnection(generation=1))  # type: ignore[arg-type]
        assert (await second).port == 6000

    async def test_a_caller_that_leaves_does_not_stop_the_others(self, make: Callable[..., Setup]):
        setup = make()
        leaving = asyncio.ensure_future(setup.connector._find('bob'))
        staying = asyncio.ensure_future(setup.connector._find('bob'))
        await eventually(lambda: setup.link.sent_of(m.GetPeerAddress.Request))
        await let_the_loop_run()

        leaving.cancel()
        setup.requests.resolve(self.reply(), FakeConnection(generation=0))  # type: ignore[arg-type]

        assert (await staying).port == 5000

    async def test_the_failure_reaches_every_caller(self, make: Callable[..., Setup], clock: ManualClock):
        setup = make()
        tasks = [asyncio.ensure_future(setup.connector._find('bob')) for _ in range(2)]
        await eventually(lambda: setup.link.sent_of(m.GetPeerAddress.Request))
        await let_the_loop_run()

        await clock.advance(SERVER_REQUEST_TIMEOUT)

        for task in tasks:
            with pytest.raises(PeerError):
                await task
        assert len(setup.connector) == 0

    async def test_a_lookup_without_a_server_connection(self, make: Callable[..., Setup]):
        setup = make()
        setup.link.lost = True

        with pytest.raises(PeerError):
            await setup.connector._find('bob')


class TestConnectToPeer:
    """The server tells us that a peer wants us to connect to it"""

    @staticmethod
    def request(port: int, *, typ: str = 'P', obfuscated_port: int | None = None) -> m.ConnectToPeer.Response:
        return m.ConnectToPeer.Response('bob', typ, LOCALHOST, port, 33, False, None, obfuscated_port)

    async def test_we_connect_and_pierce_the_firewall(self, make: Callable[..., Setup]):
        setup = make()
        received: list[bytes] = []
        expected = m.PeerPierceFirewall.Request(33).serialize()

        async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            received.append(await reader.readexactly(len(expected)))
            await reader.read()  # until the peer closes
            writer.close()

        server = await asyncio.start_server(accept, LOCALHOST, 0)
        try:
            setup.connector._on_connect_to_peer(self.request(server.sockets[0].getsockname()[1]), None)  # type: ignore[arg-type]

            await eventually(lambda: setup.incoming)
            incoming = setup.incoming[0]
            assert (incoming.username, incoming.kind, incoming.ticket, incoming.indirect) == (
                'bob',
                PeerKind.PEER,
                33,
                True,
            )
            await eventually(lambda: received)
            assert received[0] == expected
            assert setup.link.sent == []
            await incoming.connection.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_the_obfuscated_port_is_used_when_preferred(self, make: Callable[..., Setup]):
        setup = make(obfuscate=True)
        received: list[bytes] = []

        async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            received.append(await reader.readexactly(len(m.PeerPierceFirewall.Request(33).serialize()) + 4))
            await reader.read()
            writer.close()

        server = await asyncio.start_server(accept, LOCALHOST, 0)
        port = server.sockets[0].getsockname()[1]
        try:
            setup.connector._on_connect_to_peer(self.request(1, obfuscated_port=port), None)  # type: ignore[arg-type]

            await eventually(lambda: setup.incoming and received)
            assert received[0] != m.PeerPierceFirewall.Request(33).serialize()
            assert len(received[0]) == len(m.PeerPierceFirewall.Request(33).serialize()) + 4  # obfuscation key
            await setup.incoming[0].connection.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_when_we_cannot_connect_the_server_is_told(self, make: Callable[..., Setup]):
        setup = make()

        setup.connector._on_connect_to_peer(self.request(await unused_port()), None)  # type: ignore[arg-type]

        await eventually(lambda: setup.link.sent)
        assert setup.link.sent == [m.CannotConnect.Request(ticket=33, username='bob')]
        assert setup.incoming == []
        await eventually(lambda: len(setup.scope) == 0)

    async def test_a_peer_without_ports_cannot_be_connected_to(self, make: Callable[..., Setup]):
        setup = make()

        setup.connector._on_connect_to_peer(self.request(0), None)  # type: ignore[arg-type]

        await eventually(lambda: setup.link.sent)
        assert setup.link.sent == [m.CannotConnect.Request(ticket=33, username='bob')]

    async def test_an_unknown_type_is_refused(self, make: Callable[..., Setup]):
        setup = make()

        setup.connector._on_connect_to_peer(self.request(5000, typ='Z'), None)  # type: ignore[arg-type]

        await eventually(lambda: setup.link.sent)
        assert setup.link.sent == [m.CannotConnect.Request(ticket=33, username='bob')]

    async def test_requests_past_the_limit_are_refused(
        self, make: Callable[..., Setup], monkeypatch: pytest.MonkeyPatch
    ):
        setup = make()
        monkeypatch.setattr(connector_module, 'MAX_CONNECT_REQUESTS', 1)
        setup.connector._fulfilling = 1  # one is being fulfilled

        setup.connector._on_connect_to_peer(self.request(await unused_port()), None)  # type: ignore[arg-type]

        assert setup.link.sent == [m.CannotConnect.Request(ticket=33, username='bob')]
        assert len(setup.scope) == 0

    async def test_finished_requests_make_room_for_new_ones(self, make: Callable[..., Setup]):
        setup = make()

        setup.connector._on_connect_to_peer(self.request(await unused_port()), None)  # type: ignore[arg-type]
        assert setup.connector._fulfilling == 1

        await eventually(lambda: len(setup.scope) == 0)
        assert setup.connector._fulfilling == 0

    async def test_a_server_that_went_away_is_not_a_problem(self, make: Callable[..., Setup]):
        setup = make()
        setup.link.lost = True

        setup.connector._on_connect_to_peer(self.request(await unused_port()), None)  # type: ignore[arg-type]

        await eventually(lambda: len(setup.scope) == 0)
