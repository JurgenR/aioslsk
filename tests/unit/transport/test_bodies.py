"""A large reply that is read in pieces, over real connections"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from aioslsk._transport.bodies import BodyExpectation
from aioslsk._transport.connection import MessageConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.constants import PEER_READ_TIMEOUT
from aioslsk._transport.decoder import Decoder
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.pool import PeerPool
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.types import CloseReason, PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol import obfuscation
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.errors import LimitExceededError, MalformedMessageError
from tests.unit.transport.helpers import Streams, socket_pair
from tests.waiting import eventually, let_the_loop_run

SHARES = m.PeerSharesReply.Request
OTHER = m.PeerPlaceInQueueRequest.Request('other').serialize()


def frame(body: bytes) -> bytes:
    """A list of shares as far as the transport can tell"""
    return (4 + len(body)).to_bytes(4, 'little') + SHARES.MESSAGE_ID.serialize() + body


class Receiver:
    def __init__(self) -> None:
        self.pieces: list[bytes] = []
        self.open = asyncio.Event()
        self.open.set()
        self.waiting = False
        self.completed = 0
        self.stopped = False
        self.error: Exception | None = None

    @property
    def data(self) -> bytes:
        return b''.join(self.pieces)

    def begin(self, size: int) -> None:
        self.size = size

    async def receive(self, data: bytes) -> None:
        self.pieces.append(data)
        self.waiting = True
        await self.open.wait()
        self.waiting = False
        if self.error is not None:
            raise self.error

    def stop(self) -> None:
        self.stopped = True

    def complete(self) -> None:
        self.completed += 1
        if self.error is not None:
            raise self.error


class Peers:
    """The pool, with connections of which the test has the other end"""

    def __init__(self, scope: TaskScope, clock: ManualClock) -> None:
        self.clock = clock
        self.requests = RequestRegistry(clock, strict=True)
        self.router = Router(self.requests, strict=True)
        self.messages: list[object] = []
        self.router.register(m.PeerPlaceInQueueRequest.Request, lambda msg, _: self.messages.append(msg), owner='test')
        self.pool = PeerPool(None, self.router, self.requests, scope)  # type: ignore[arg-type]
        self.decoder = Decoder()

    def add(self, streams: Streams, username: str = 'alice', *, obfuscated: bool = False) -> MessageConnection:
        connection = MessageConnection(
            streams.reader,
            streams.writer,
            Channel.PEER,
            decoder=self.decoder,
            clock=self.clock,
            username=username,
            obfuscated=obfuscated,
            budget=self.decoder.frames,
        )
        self.pool.adopt(IncomingPeer(username, PeerKind.PEER, connection, 1, indirect=False))
        return connection

    def expect(self, receiver: Receiver) -> BodyExpectation:
        return self.requests.expect_body(SHARES, peer='alice', receiver=receiver)


@pytest.fixture
async def peers(scope: TaskScope, clock: ManualClock) -> AsyncIterator[Peers]:
    peers = Peers(scope, clock)
    yield peers
    await peers.pool.close()
    await peers.decoder.close()
    assert len(peers.requests) == 0


@pytest.fixture
def receiver() -> Receiver:
    return Receiver()


class TestReceiving:
    @pytest.mark.parametrize('obfuscated', [False, True])
    async def test_a_body_comes_in_pieces(self, peers: Peers, receiver: Receiver, obfuscated: bool):
        body = bytes(range(251)) * 5000
        messages = [OTHER, frame(body), OTHER]
        async with socket_pair() as (ours, theirs):
            peers.add(ours, obfuscated=obfuscated)
            async with peers.expect(receiver) as expectation:
                for message in messages:
                    theirs.writer.write(obfuscation.encode(message) if obfuscated else message)

                await expectation.wait(5)
                await eventually(lambda: len(peers.messages) == 2)

            assert receiver.data == body
            assert receiver.size == len(body)
            assert len(receiver.pieces) > 1
            assert receiver.completed == 1
            await peers.pool.close()

    async def test_what_is_there_is_given_before_the_rest_came(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            async with peers.expect(receiver) as expectation:
                theirs.writer.write(frame(b'first, second')[:-6])
                await eventually(lambda: receiver.data == b'first, ')
                assert receiver.completed == 0

                theirs.writer.write(b'second')
                await expectation.wait(5)

            assert receiver.data == b'first, second'
            await peers.pool.close()

    async def test_no_memory_for_frames_is_taken(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            async with peers.expect(receiver):
                theirs.writer.write(frame(bytes(1_000_000))[:500_000])
                await eventually(lambda: len(receiver.data) > 400_000)

                assert peers.decoder.frames.used == 0

            await peers.pool.close()

    async def test_the_peer_is_not_read_while_a_piece_is_being_used(
        self, peers: Peers, receiver: Receiver, clock: ManualClock
    ):
        receiver.open.clear()
        async with socket_pair() as (ours, theirs):
            connection = peers.add(ours)
            async with peers.expect(receiver) as expectation:
                theirs.writer.write(frame(bytes(3_000_000)))
                await eventually(lambda: receiver.waiting)
                await let_the_loop_run()
                assert len(receiver.pieces) == 1

                # The peer is not idle, it is waiting for us
                await clock.advance(PEER_READ_TIMEOUT * 3)
                assert connection.close_reason is None

                receiver.open.set()
                await expectation.wait(5)

            assert len(receiver.data) == 3_000_000
            await peers.pool.close()

    async def test_a_peer_that_stops_sending_is_given_up(self, peers: Peers, receiver: Receiver, clock: ManualClock):
        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            async with peers.expect(receiver) as expectation:
                theirs.writer.write(frame(bytes(100))[:50])
                await eventually(lambda: receiver.pieces)
                await clock.advance(PEER_READ_TIMEOUT)

                with pytest.raises(ConnectionLost) as info:
                    await expectation.wait(5)

            assert info.value.reason is CloseReason.TIMEOUT
            await peers.pool.close()

    async def test_what_we_send_does_not_keep_it_waiting(self, peers: Peers, receiver: Receiver, clock: ManualClock):
        async with socket_pair() as (ours, theirs):
            connection = peers.add(ours)
            async with peers.expect(receiver) as expectation:
                theirs.writer.write(frame(bytes(100))[:50])
                await eventually(lambda: receiver.pieces)
                for _ in range(6):
                    assert connection.close_reason is None
                    await connection.send(m.PeerPlaceInQueueRequest.Request('other'))
                    await clock.advance(PEER_READ_TIMEOUT / 6)

                with pytest.raises(ConnectionLost):
                    await expectation.wait(5)

            await peers.pool.close()

    async def test_a_slow_body_is_waited_for(self, peers: Peers, receiver: Receiver, clock: ManualClock):
        async with socket_pair() as (ours, theirs):
            connection = peers.add(ours)
            async with peers.expect(receiver) as expectation:
                body = frame(bytes(10))
                theirs.writer.write(body[:-6])
                for index in range(len(body) - 6, len(body)):
                    await clock.advance(PEER_READ_TIMEOUT - 1)
                    before = len(receiver.data)
                    theirs.writer.write(body[index : index + 1])
                    await eventually(lambda before=before: len(receiver.data) > before)

                await expectation.wait(5)

            # From here on what we send counts again
            await clock.advance(PEER_READ_TIMEOUT - 1)
            await connection.send(m.PeerPlaceInQueueRequest.Request('other'))
            await clock.advance(PEER_READ_TIMEOUT - 1)
            assert connection.close_reason is None
            await peers.pool.close()

    async def test_a_connection_that_ends_inside_the_body(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            async with peers.expect(receiver) as expectation:
                theirs.writer.write(frame(bytes(100))[:50])
                theirs.writer.close()

                with pytest.raises(ConnectionLost):
                    await expectation.wait(5)

            assert receiver.completed == 0
            await peers.pool.close()

    async def test_an_empty_body_is_complete_at_once(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            async with peers.expect(receiver) as expectation:
                theirs.writer.write(frame(b''))
                await expectation.wait(5)

            assert (receiver.pieces, receiver.completed) == ([], 1)
            await peers.pool.close()


class TestRefusing:
    @pytest.mark.parametrize('at_the_end', [False, True])
    async def test_a_body_that_cannot_be_read(self, peers: Peers, receiver: Receiver, at_the_end: bool):
        """The connection is still good for what comes after it"""
        async with socket_pair() as (ours, theirs):
            connection = peers.add(ours)
            async with peers.expect(receiver) as expectation:
                receiver.error = MalformedMessageError("no")
                theirs.writer.write(frame(b'' if at_the_end else bytes(2_000_000)) + OTHER)

                with pytest.raises(MalformedMessageError):
                    await expectation.wait(5)

                await eventually(lambda: peers.messages)

            assert len(receiver.pieces) == (0 if at_the_end else 1)
            assert connection.close_reason is None
            await peers.pool.close()

    async def test_a_body_over_a_limit_ends_the_connection(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, theirs):
            connection = peers.add(ours)
            async with peers.expect(receiver) as expectation:
                receiver.error = LimitExceededError("too much")
                theirs.writer.write(frame(bytes(100)))

                with pytest.raises(LimitExceededError):
                    await expectation.wait(5)

            await eventually(lambda: connection.close_reason is CloseReason.PROTOCOL_ERROR)
            await peers.pool.close()

    async def test_a_body_that_nobody_asked_for_is_skipped(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, theirs), socket_pair() as (bob, from_bob):
            peers.add(ours)
            peers.add(bob, 'bob')
            async with peers.expect(receiver) as expectation:
                from_bob.writer.write(frame(bytes(2_000_000)) + OTHER)
                await eventually(lambda: peers.messages)
                assert receiver.pieces == []

                theirs.writer.write(frame(b'one') + frame(b'two') + OTHER)
                await expectation.wait(5)
                await eventually(lambda: len(peers.messages) == 2)

            assert receiver.data == b'one'
            await peers.pool.close()

    async def test_the_message_itself_can_still_be_waited_for(self, peers: Peers):
        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            async with peers.requests.expect(SHARES, peer='alice') as expectation:
                message = SHARES([], locked_directories=[])
                theirs.writer.write(message.serialize())

                assert await expectation.wait(5) == message

            await peers.pool.close()


class TestWaiting:
    async def test_it_takes_too_long(self, peers: Peers, receiver: Receiver, clock: ManualClock):
        async with peers.expect(receiver) as expectation:
            assert peers.requests.pending_for_peer('alice') == 1
            waiting = asyncio.ensure_future(expectation.wait(10))
            await let_the_loop_run()
            await clock.advance(10)

            with pytest.raises(TimeoutError):
                await waiting

        assert peers.requests.pending_for_peer('alice') == 0

    async def test_the_client_stops(self, peers: Peers, receiver: Receiver):
        async with peers.expect(receiver) as expectation:
            peers.requests.fail_peers(RuntimeError("stopped"))

            with pytest.raises(RuntimeError, match='stopped'):
                await expectation.wait(10)

    async def test_who_leaves_gets_nothing_more(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            async with peers.expect(receiver):
                theirs.writer.write(frame(bytes(1000))[:500])
                await eventually(lambda: receiver.pieces)

            before = len(receiver.data)
            theirs.writer.write(bytes(508) + OTHER)
            await eventually(lambda: peers.messages)

            assert (len(receiver.data), receiver.completed) == (before, 0)
            await peers.pool.close()

    @pytest.mark.parametrize('end', ['timeout', 'cancelled', 'cancelled again', 'stopped'])
    async def test_the_receiver_is_not_used_after_it(
        self, peers: Peers, receiver: Receiver, clock: ManualClock, scope: TaskScope, end: str
    ):
        """What it writes to can be closed when the block was left"""
        receiver.open.clear()
        left = False

        async def ask() -> None:
            nonlocal left
            try:
                async with peers.expect(receiver) as expectation:
                    await expectation.wait(10)

            except (TimeoutError, RuntimeError):
                pass

            finally:
                assert not receiver.waiting
                left = True

        async with socket_pair() as (ours, theirs):
            peers.add(ours)
            asking = scope.spawn(ask(), name='ask')
            await let_the_loop_run()
            theirs.writer.write(frame(bytes(1000))[:500])
            await eventually(lambda: receiver.waiting)

            if end == 'timeout':
                await clock.advance(10)

            elif end == 'stopped':
                peers.requests.fail_peers(RuntimeError("stopped"))

            else:
                asking.cancel()

            await eventually(lambda: receiver.stopped)
            if end == 'cancelled again':
                asking.cancel()

            await let_the_loop_run()
            assert not left

            receiver.open.set()
            await asyncio.wait([asking])
            assert left
            assert asking.cancelled() == end.startswith('cancelled')
            pieces = len(receiver.pieces)
            theirs.writer.write(bytes(508) + OTHER)
            await eventually(lambda: peers.messages)
            assert len(receiver.pieces) == pieces
            await peers.pool.close()

    async def test_a_closed_connection_brings_no_reply(self, peers: Peers, receiver: Receiver):
        async with socket_pair() as (ours, _):
            connection = peers.add(ours)
            async with peers.expect(receiver) as expectation:
                connection.abort()
                sink = peers.requests.body_sink(connection, int(SHARES.MESSAGE_ID), 4)
                assert sink is not None
                await sink.write(b'late')

                assert expectation.connection is None
                assert receiver.pieces == []

            await peers.pool.close()

    async def test_a_user_is_asked_one_thing_at_a_time(self, peers: Peers, receiver: Receiver):
        async with peers.expect(receiver):
            with pytest.raises(RuntimeError):
                async with peers.expect(Receiver()):
                    pass

    async def test_only_what_is_meant_for_it_comes_in_pieces(self, peers: Peers, receiver: Receiver):
        with pytest.raises(ValueError):
            peers.requests.expect_body(m.PeerUserInfoReply.Request, peer='alice', receiver=receiver)
