from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import pytest
import pytest_asyncio

from aioslsk._model.errors import PeerError
from aioslsk._transport.connection import MessageConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.decoder import Decoder
from aioslsk._transport import pool as pool_module
from aioslsk._transport.pool import PeerPool
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.types import CloseReason, PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.messages import PeerPlaceInQueueRequest, PeerUserInfoReply, PeerUserInfoRequest
from tests.waiting import eventually

from .helpers import Streams, socket_pair

UNIT = 4096


class FakeConnector:
    """Makes connections out of the socket pairs that the test hands it"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release: asyncio.Event = asyncio.Event()
        self.make: Callable[[str], MessageConnection] | None = None
        self.error: Exception | None = None

    async def connect(self, username: str, kind: PeerKind) -> MessageConnection:
        self.calls.append(username)
        await self.release.wait()
        if self.error is not None:
            raise self.error
        assert self.make is not None
        return self.make(username)


@pytest_asyncio.fixture
async def decoder() -> AsyncIterator[Decoder]:
    decoder = Decoder()
    yield decoder
    await decoder.close()


@pytest.fixture
def connector() -> FakeConnector:
    return FakeConnector()


@pytest.fixture
def requests(clock: ManualClock) -> RequestRegistry:
    return RequestRegistry(clock, strict=True)


@pytest.fixture
def received() -> list[tuple[object, str | None]]:
    return []


@pytest.fixture
def pool(connector: FakeConnector, requests: RequestRegistry, scope: TaskScope, received: list) -> PeerPool:
    router = Router(requests, strict=True)
    router.register(PeerUserInfoRequest.Request, lambda m, c: received.append((m, c.username)), owner='test')
    router.register(PeerPlaceInQueueRequest.Request, lambda m, c: received.append((m, c.username)), owner='test')
    return PeerPool(connector, router, requests, scope)  # type: ignore[arg-type]


def make_connection(
    streams: Streams, username: str, decoder: Decoder, clock: ManualClock, **timeouts: float
) -> MessageConnection:
    return MessageConnection(
        streams.reader, streams.writer, Channel.PEER, decoder=decoder, clock=clock, username=username, **timeouts
    )


def incoming(connection: MessageConnection) -> IncomingPeer:
    return IncomingPeer(connection.username or '', PeerKind.PEER, connection, 1, indirect=False)


class TestGet:
    async def test_callers_share_one_connect(
        self, pool: PeerPool, connector: FakeConnector, decoder: Decoder, clock: ManualClock
    ):
        async with socket_pair() as (ours, _):
            connector.make = lambda name: make_connection(ours, name, decoder, clock)
            callers = [asyncio.ensure_future(pool.get('alice')) for _ in range(3)]
            await eventually(lambda: connector.calls)

            connector.release.set()
            connections = await asyncio.gather(*callers)

            assert connector.calls == ['alice']
            assert connections[0] is connections[1] is connections[2]
            await pool.close()
        assert len(pool) == 0

    async def test_a_failure_is_for_everybody(self, pool: PeerPool, connector: FakeConnector):
        connector.error = PeerError("no")
        connector.release.set()

        results = await asyncio.gather(pool.get('alice'), pool.get('alice'), return_exceptions=True)

        assert all(isinstance(result, PeerError) for result in results)
        assert len(pool) == 0

    async def test_the_next_call_after_a_failure_tries_again(self, pool: PeerPool, connector: FakeConnector):
        connector.error = PeerError("no")
        connector.release.set()
        with pytest.raises(PeerError):
            await pool.get('alice')

        with pytest.raises(PeerError):
            await pool.get('alice')

        assert connector.calls == ['alice', 'alice']

    async def test_leaving_callers_do_not_stop_the_connect(
        self, pool: PeerPool, connector: FakeConnector, decoder: Decoder, clock: ManualClock
    ):
        async with socket_pair() as (ours, _):
            connector.make = lambda name: make_connection(ours, name, decoder, clock)
            leaving = asyncio.ensure_future(pool.get('alice'))
            staying = asyncio.ensure_future(pool.get('alice'))
            await eventually(lambda: connector.calls)

            leaving.cancel()
            connector.release.set()

            assert not (await staying).closed.done()
            with pytest.raises(asyncio.CancelledError):
                await leaving
            await pool.close()

    async def test_a_caller_that_leaves_while_the_connect_is_stopped(self, pool: PeerPool, connector: FakeConnector):
        """It was cancelled itself, so it does not get the error of the pool"""
        leaving = asyncio.ensure_future(pool.get('alice'))
        await eventually(lambda: connector.calls)
        connect = pool._connecting['alice']

        connect.add_done_callback(lambda _: leaving.cancel())
        await pool.close()

        with pytest.raises(asyncio.CancelledError):
            await leaving

    async def test_a_connection_that_ends_is_forgotten(
        self, pool: PeerPool, connector: FakeConnector, decoder: Decoder, clock: ManualClock
    ):
        async with socket_pair() as (ours, theirs):
            connector.make = lambda name: make_connection(ours, name, decoder, clock)
            connector.release.set()
            connection = await pool.get('alice')

            theirs.writer.close()

            await eventually(lambda: connection.closed.done())
            await eventually(lambda: pool.connections('alice') == [])
            await eventually(lambda: len(pool) == 0)


class TestMessages:
    async def test_messages_of_an_adopted_connection_are_dispatched(
        self, pool: PeerPool, decoder: Decoder, clock: ManualClock, received: list
    ):
        async with socket_pair() as (ours, theirs):
            pool.adopt(incoming(make_connection(ours, 'alice', decoder, clock)))
            peer = make_connection(theirs, 'me', decoder, clock)

            await peer.send(PeerUserInfoRequest.Request())

            await eventually(lambda: received)
            assert received == [(PeerUserInfoRequest.Request(), 'alice')]
            await peer.close()
            await pool.close()

    async def test_a_user_cannot_keep_more_connections_than_the_limit(
        self, pool: PeerPool, decoder: Decoder, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(pool_module, 'MAX_PEER_CONNECTIONS', 2)
        async with socket_pair() as (a1, _), socket_pair() as (a2, _), socket_pair() as (a3, _):
            first, second, third = (make_connection(s, 'alice', decoder, clock) for s in (a1, a2, a3))

            for connection in (first, second, third):
                pool.adopt(incoming(connection))

            await eventually(lambda: third.closed.done())
            assert third.close_reason is CloseReason.OVERLOADED
            assert pool.connections('alice') == [first, second]
            await pool.close()

    async def test_the_limit_is_per_user(
        self, pool: PeerPool, decoder: Decoder, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(pool_module, 'MAX_PEER_CONNECTIONS', 1)
        async with socket_pair() as (a1, _), socket_pair() as (a2, _):
            alice, bob = make_connection(a1, 'alice', decoder, clock), make_connection(a2, 'bob', decoder, clock)

            pool.adopt(incoming(alice))
            pool.adopt(incoming(bob))

            assert pool.connections('alice') == [alice]
            assert pool.connections('bob') == [bob]
            await pool.close()

    async def test_only_peer_connections_are_adopted(self, pool: PeerPool, decoder: Decoder, clock: ManualClock):
        async with socket_pair() as (ours, _):
            connection = make_connection(ours, 'alice', decoder, clock)

            with pytest.raises(ValueError):
                pool.adopt(IncomingPeer('alice', PeerKind.FILE, connection, 1, indirect=False))  # type: ignore[arg-type]

            await connection.close()


class TestClosing:
    async def test_connects_in_progress_are_stopped(self, pool: PeerPool, connector: FakeConnector):
        callers = [asyncio.ensure_future(pool.get('alice')) for _ in range(2)]
        await eventually(lambda: connector.calls)

        await pool.close()

        for caller in callers:
            with pytest.raises(PeerError):
                await caller
        assert len(pool) == 0

    async def test_nothing_is_handed_out_after_closing(self, pool: PeerPool):
        await pool.close()

        with pytest.raises(PeerError):
            await pool.get('alice')

    async def test_a_connection_that_arrives_after_closing_is_closed(
        self, pool: PeerPool, decoder: Decoder, clock: ManualClock
    ):
        async with socket_pair() as (ours, theirs):
            await pool.close()
            connection = make_connection(ours, 'alice', decoder, clock)

            pool.adopt(incoming(connection))

            assert connection.closed.done()
            assert len(pool) == 0
            assert await asyncio.wait_for(theirs.reader.read(), 5) == b''

    async def test_a_connection_that_arrives_while_the_scope_closes_is_closed(
        self, pool: PeerPool, scope: TaskScope, decoder: Decoder, clock: ManualClock
    ):
        async with socket_pair() as (ours, theirs):
            await scope.close(5)
            connection = make_connection(ours, 'alice', decoder, clock)

            pool.adopt(incoming(connection))

            assert connection.closed.done()
            assert len(pool) == 0
            assert await asyncio.wait_for(theirs.reader.read(), 5) == b''

    async def test_the_pool_as_a_whole_has_a_limit(
        self, pool: PeerPool, decoder: Decoder, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(pool_module, 'MAX_POOL_CONNECTIONS', 1)
        async with socket_pair() as (a1, _), socket_pair() as (a2, _):
            first, second = make_connection(a1, 'alice', decoder, clock), make_connection(a2, 'bob', decoder, clock)

            pool.adopt(incoming(first))
            pool.adopt(incoming(second))

            assert not first.closed.done()
            assert second.close_reason is CloseReason.OVERLOADED
            await pool.close()


class TestUnused:
    """A second connection to a user, that the user may send a reply over"""

    @pytest_asyncio.fixture
    async def unused(self, pool: PeerPool, decoder: Decoder, clock: ManualClock) -> AsyncIterator[MessageConnection]:
        async with socket_pair() as (ours, _):
            connection = make_connection(ours, 'alice', decoder, clock, read_timeout=60, unused_timeout=10)
            pool.adopt(incoming(connection))
            yield connection
            await pool.close()

    async def test_it_is_closed_when_nothing_is_expected(
        self, pool: PeerPool, unused: MessageConnection, clock: ManualClock
    ):
        await clock.advance(10)

        assert unused.close_reason is CloseReason.TIMEOUT
        await eventually(lambda: len(pool) == 0)

    async def test_it_stays_while_a_reply_is_expected(
        self, unused: MessageConnection, requests: RequestRegistry, clock: ManualClock
    ):
        async with requests.expect(PeerUserInfoReply.Request, peer='alice'):
            await clock.advance(59)

            assert unused.close_reason is None

    async def test_a_reply_of_somebody_else_does_not_matter(
        self, unused: MessageConnection, requests: RequestRegistry, clock: ManualClock
    ):
        async with requests.expect(PeerUserInfoReply.Request, peer='bob'):
            await clock.advance(10)

            assert unused.close_reason is CloseReason.TIMEOUT

    async def test_it_stays_while_work_uses_it(self, pool: PeerPool, unused: MessageConnection, clock: ManualClock):
        with pool.busy(unused):
            await clock.advance(59)

            assert unused.close_reason is None


class TestOutgoingLimit:
    async def test_connects_count_against_the_limit_of_the_pool(
        self,
        pool: PeerPool,
        connector: FakeConnector,
        decoder: Decoder,
        clock: ManualClock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(pool_module, 'MAX_POOL_CONNECTIONS', 2)
        connector.release.clear()
        first = asyncio.ensure_future(pool.get('alice'))
        second = asyncio.ensure_future(pool.get('bob'))
        await eventually(lambda: len(connector.calls) == 2)

        with pytest.raises(PeerError):
            await pool.get('carol')

        assert connector.calls == ['alice', 'bob']
        await pool.close()
        await asyncio.gather(first, second, return_exceptions=True)

    async def test_a_connection_that_arrives_when_the_pool_filled_up_meanwhile_is_closed(
        self,
        pool: PeerPool,
        connector: FakeConnector,
        decoder: Decoder,
        clock: ManualClock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(pool_module, 'MAX_POOL_CONNECTIONS', 1)
        async with socket_pair() as (outgoing, _), socket_pair() as (arrived, _):
            connector.make = lambda name: make_connection(outgoing, name, decoder, clock)
            waiting = asyncio.ensure_future(pool.get('alice'))
            await eventually(lambda: connector.calls)
            pool.adopt(incoming(make_connection(arrived, 'bob', decoder, clock)))

            connector.release.set()

            with pytest.raises(PeerError):
                await waiting
            assert len(pool) == 1
            await pool.close()


class TestCloseIfIdle:
    @pytest_asyncio.fixture
    async def adopted(
        self, pool: PeerPool, decoder: Decoder, clock: ManualClock
    ) -> AsyncIterator[tuple[MessageConnection, Streams]]:
        async with socket_pair() as (ours, theirs):
            connection = make_connection(ours, 'alice', decoder, clock)
            pool.adopt(incoming(connection))
            yield connection, theirs
            await pool.close()

    async def test_nothing_needs_it(self, pool: PeerPool, adopted: tuple[MessageConnection, Streams]):
        connection, _ = adopted

        assert pool.close_if_idle(connection)

        await eventually(lambda: connection.closed.done())
        await eventually(lambda: pool.connections('alice') == [])

    async def test_a_connection_that_is_being_closed_is_not_handed_out(
        self,
        pool: PeerPool,
        connector: FakeConnector,
        decoder: Decoder,
        clock: ManualClock,
        adopted: tuple[MessageConnection, Streams],
    ):
        connection, _ = adopted

        assert pool.close_if_idle(connection)

        # Before the loop has run again: the pool no longer offers it
        assert pool.connections('alice') == []
        async with socket_pair() as (ours, _):
            connector.make = lambda name: make_connection(ours, name, decoder, clock)
            connector.release.set()
            other = await pool.get('alice')
            assert other is not connection
            assert not other.closed.done()
            await pool.close()

    async def test_a_request_is_waiting_for_a_reply(
        self, pool: PeerPool, requests: RequestRegistry, adopted: tuple[MessageConnection, Streams]
    ):
        connection, _ = adopted

        async with requests.expect(PeerUserInfoRequest.Request, peer='alice'):
            assert not pool.close_if_idle(connection)

        assert pool.close_if_idle(connection)

    async def test_a_request_to_somebody_else_does_not_matter(
        self, pool: PeerPool, requests: RequestRegistry, adopted: tuple[MessageConnection, Streams]
    ):
        connection, _ = adopted

        async with requests.expect(PeerUserInfoRequest.Request, peer='bob'):
            assert pool.close_if_idle(connection)

    async def test_work_is_using_it(self, pool: PeerPool, adopted: tuple[MessageConnection, Streams]):
        connection, _ = adopted

        with pool.busy(connection):
            assert not pool.close_if_idle(connection)

        assert pool.close_if_idle(connection)

    async def test_data_is_waiting_to_be_sent(self, pool: PeerPool, adopted: tuple[MessageConnection, Streams]):
        connection, theirs = adopted
        written = 0
        # The peer does not read, so what is written ends up in the buffer
        while not connection.buffered:
            connection._writer.write(b'\x00' * (UNIT * 64))
            written += UNIT * 64
            await asyncio.sleep(0)

        assert not pool.close_if_idle(connection)

        await theirs.reader.readexactly(written)
        await eventually(lambda: not connection.buffered)
        assert pool.close_if_idle(connection)

    async def test_a_connection_that_we_opened_stays(
        self, pool: PeerPool, connector: FakeConnector, decoder: Decoder, clock: ManualClock
    ):
        async with socket_pair() as (ours, _):
            connector.make = lambda name: make_connection(ours, name, decoder, clock)
            connector.release.set()
            connection = await pool.get('alice')

            assert not pool.close_if_idle(connection)
            await pool.close()

    async def test_an_unknown_connection(self, pool: PeerPool, decoder: Decoder, clock: ManualClock):
        async with socket_pair() as (ours, _):
            connection = make_connection(ours, 'alice', decoder, clock)

            assert not pool.close_if_idle(connection)
            await connection.close()
