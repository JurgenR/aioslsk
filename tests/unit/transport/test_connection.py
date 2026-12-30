"""Message and file connections on real sockets"""

import asyncio
from collections.abc import AsyncIterator
import struct
import threading
import zlib

import pytest
import pytest_asyncio

from aioslsk._transport.constants import DISCONNECT_TIMEOUT, FRAME_PROGRESS_SIZE
from aioslsk._transport.connection import FileConnection, MessageConnection
from aioslsk._transport.decoder import Decoder
from aioslsk._transport.errors import ConnectionLost, ConnectionOverloaded
from aioslsk._transport.limits import RateLimits
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._model.config import LimitsConfig
from aioslsk.protocol import obfuscation
from aioslsk.protocol.codec import Channel, ProtocolLimits
from aioslsk.protocol.messages import PeerPlaceInQueueRequest, PeerUserInfoRequest
from aioslsk.protocol.primitives import uint32

from tests.waiting import eventually, let_the_loop_run

from .helpers import Streams, socket_pair


DECODERS: list[Decoder] = []


@pytest_asyncio.fixture(autouse=True)
async def close_decoders():
    """A decoder starts its threads when it needs them, they have to be stopped"""
    yield
    while DECODERS:
        await DECODERS.pop().close()


def connection(streams: Streams, clock: ManualClock, **kwargs) -> MessageConnection:
    decoder = kwargs.pop('decoder', None) or Decoder()
    DECODERS.append(decoder)
    return MessageConnection(
        streams.reader, streams.writer, kwargs.pop('kind', Channel.PEER), decoder=decoder, clock=clock, **kwargs
    )


async def close_by_timeout(conn: MessageConnection | FileConnection, clock: ManualClock) -> None:
    """Close a connection whose peer does not read: it takes the timeout"""
    task = asyncio.create_task(conn.close())
    await clock.settle()
    await clock.advance(DISCONNECT_TIMEOUT)
    async with asyncio.timeout(5):  # real time, only spent when the close hangs
        await task


async def times_out(sending: asyncio.Future[None], clock: ManualClock, seconds: float) -> None:
    """Wait until sending to a peer that does not read is given up. The system
    can go on taking a little for a while, which counts as progress
    """
    for _ in range(100):
        await let_the_loop_run()
        await clock.advance(seconds)
        if sending.done():
            break

    else:
        sending.cancel()

    with pytest.raises(ConnectionLost) as info:
        await sending
    assert info.value.reason is CloseReason.TIMEOUT


async def collect(conn: MessageConnection, count: int) -> list:
    messages = []
    async for message in conn.messages():
        messages.append(message)
        if len(messages) == count:
            break
    return messages


class TestMessages:
    async def test_messages_arrive_in_order(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            left, right = connection(a, clock), connection(b, clock)

            await left.send(PeerPlaceInQueueRequest.Request('one'), PeerUserInfoRequest.Request())
            left.send_nowait(PeerPlaceInQueueRequest.Request('two'))

            received = await collect(right, 3)
            assert received == [
                PeerPlaceInQueueRequest.Request('one'),
                PeerUserInfoRequest.Request(),
                PeerPlaceInQueueRequest.Request('two'),
            ]
            await left.close()
            await right.close()

    async def test_receive_reads_one_message(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            left, right = connection(a, clock), connection(b, clock)

            await left.send(PeerUserInfoRequest.Request())

            assert await right.receive() == PeerUserInfoRequest.Request()
            await left.close()
            await right.close()

    async def test_the_stream_ends_when_the_peer_closes(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            left, right = connection(a, clock), connection(b, clock)
            await left.send(PeerUserInfoRequest.Request())
            await left.close()

            assert await collect(right, 5) == [PeerUserInfoRequest.Request()]
            assert await right.closed == CloseReason.EOF
            await right.close()

    async def test_closing_ends_the_iteration_quietly(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock)
            task = asyncio.create_task(collect(conn, 5))
            await clock.settle()

            await conn.close()

            assert await task == []
            assert conn.close_reason is CloseReason.REQUESTED

    async def test_close_is_idempotent_and_the_first_reason_wins(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock)

            await conn.close(CloseReason.OVERLOADED)
            await conn.close(CloseReason.REQUESTED)

            assert conn.close_reason is CloseReason.OVERLOADED

    async def test_sending_on_a_closed_connection_fails(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock)
            await conn.close()

            with pytest.raises(ConnectionLost):
                await conn.send(PeerUserInfoRequest.Request())
            with pytest.raises(ConnectionLost):
                conn.send_nowait(PeerUserInfoRequest.Request())

    async def test_the_address_of_the_peer(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn = connection(a, clock, username='alice')

            assert conn.host == '127.0.0.1'
            assert conn.port == b.writer.get_extra_info('sockname')[1]
            assert conn.local_host == '127.0.0.1'
            assert conn.username == 'alice'
            await conn.close()


class TestObfuscation:
    async def test_obfuscated_messages_arrive_and_are_not_plain_on_the_wire(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            left = connection(a, clock, obfuscated=True)

            await left.send(PeerPlaceInQueueRequest.Request('secret-file-name'))

            wire = await b.reader.read(1000)
            assert b'secret-file-name' not in wire
            frame = obfuscation.decode(wire)
            assert b'secret-file-name' in frame
            await left.close()

    async def test_a_batch_has_a_key_for_every_message(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            left, right = connection(a, clock, obfuscated=True), connection(b, clock, obfuscated=True)

            await left.send(PeerPlaceInQueueRequest.Request('one'), PeerUserInfoRequest.Request())
            left.send_nowait(PeerPlaceInQueueRequest.Request('two'), PeerUserInfoRequest.Request())

            async with asyncio.timeout(5):  # a lost frame is waited for forever
                received = await collect(right, 4)
            assert received == [
                PeerPlaceInQueueRequest.Request('one'),
                PeerUserInfoRequest.Request(),
                PeerPlaceInQueueRequest.Request('two'),
                PeerUserInfoRequest.Request(),
            ]
            await left.close()
            await right.close()

    async def test_both_ends_obfuscated(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            left, right = connection(a, clock, obfuscated=True), connection(b, clock, obfuscated=True)

            await left.send(PeerUserInfoRequest.Request())

            assert await right.receive() == PeerUserInfoRequest.Request()
            await left.close()
            await right.close()

    async def test_switching_to_plain(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            left, right = connection(a, clock, obfuscated=True), connection(b, clock, obfuscated=True)
            await left.send(PeerUserInfoRequest.Request())
            assert await right.receive() == PeerUserInfoRequest.Request()

            left.set_obfuscated(False)
            right.set_obfuscated(False)
            await left.send(PeerUserInfoRequest.Request())

            assert await right.receive() == PeerUserInfoRequest.Request()
            await left.close()
            await right.close()


class TestIdleTimeout:
    async def test_a_silent_connection_is_closed(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, read_timeout=60)
            task = asyncio.create_task(collect(conn, 1))
            await clock.settle()

            await clock.advance(60)

            with pytest.raises(ConnectionLost) as info:
                await task
            assert info.value.reason is CloseReason.TIMEOUT
            assert conn.close_reason is CloseReason.TIMEOUT
            await conn.close()

    async def test_sending_counts_as_activity(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, read_timeout=60)
            task = asyncio.create_task(collect(conn, 1))
            await clock.settle()

            await clock.advance(50)
            await conn.send(PeerUserInfoRequest.Request())
            await clock.advance(50)

            assert conn.close_reason is None
            await clock.advance(10)
            with pytest.raises(ConnectionLost) as info:
                await task
            assert info.value.reason is CloseReason.TIMEOUT
            await conn.close()

    async def test_receiving_counts_as_activity(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn, other = connection(a, clock, read_timeout=60), connection(b, clock)
            task = asyncio.create_task(collect(conn, 2))
            await clock.settle()

            await clock.advance(50)
            await other.send(PeerUserInfoRequest.Request())
            await clock.settle()
            await clock.advance(50)
            assert conn.close_reason is None
            await other.send(PeerUserInfoRequest.Request())

            assert len(await task) == 2
            await conn.close()
            await other.close()

    async def test_closing_leaves_no_timer_behind(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock)
            assert clock.pending_timers == 1

            await conn.close()

            assert clock.pending_timers == 0


class TestUnusedTimeout:
    """A connection on which nothing was sent or received yet"""

    async def test_it_is_closed_early(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, read_timeout=60, unused_timeout=10)

            await clock.advance(9)
            assert conn.close_reason is None

            await clock.advance(1)
            assert conn.close_reason is CloseReason.TIMEOUT
            await conn.close()

    async def test_sending_gives_it_the_read_timeout(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, read_timeout=60, unused_timeout=10)
            await clock.advance(9)
            await conn.send(PeerUserInfoRequest.Request())

            await clock.advance(59)
            assert conn.close_reason is None

            await clock.advance(1)
            assert conn.close_reason is CloseReason.TIMEOUT
            await conn.close()

    async def test_a_first_message_that_begins_to_arrive_does_too(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn = connection(a, clock, read_timeout=60, unused_timeout=10)
            task = asyncio.create_task(collect(conn, 1))
            data = PeerPlaceInQueueRequest.Request('x' * 1000).serialize()
            await clock.advance(9)
            b.writer.write(data[:100])
            await eventually(lambda: conn._used)

            await clock.advance(59)
            assert conn.close_reason is None

            b.writer.write(data[100:])
            assert await task == [PeerPlaceInQueueRequest.Request('x' * 1000)]
            await conn.close()

    async def test_while_it_is_needed_it_has_the_read_timeout(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, read_timeout=60, unused_timeout=10)
            conn.needed = lambda: True

            await clock.advance(59)
            assert conn.close_reason is None

            await clock.advance(1)
            assert conn.close_reason is CloseReason.TIMEOUT
            await conn.close()


class TestAbort:
    """Closing without waiting, for a peer that does not take what was sent"""

    @staticmethod
    async def stuck(ours: Streams, theirs: Streams, clock: ManualClock) -> tuple[MessageConnection, asyncio.Task]:
        """A connection that is being read from, to a peer that reads nothing"""
        theirs.writer.transport.pause_reading()  # type: ignore[attr-defined]
        conn = connection(ours, clock)
        reading = asyncio.create_task(collect(conn, 1))
        while conn.buffered < 100_000:
            conn.send_nowait(PeerPlaceInQueueRequest.Request('x' * 50_000))
            await let_the_loop_run()

        return conn, reading

    async def test_what_the_peer_does_not_take_in_time_is_dropped(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn, reading = await self.stuck(a, b, clock)

            conn.abort()
            await let_the_loop_run()
            assert not reading.done()

            # Nobody calls close(): the reader does, and it waits for the end
            await clock.advance(DISCONNECT_TIMEOUT)
            async with asyncio.timeout(5):
                await reading

            assert conn.buffered == 0
            await conn.close()
            assert clock.pending_timers == 0

    async def test_what_an_overloaded_peer_did_not_read_is_dropped_at_once(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn, reading = await self.stuck(a, b, clock)

            conn.abort(CloseReason.OVERLOADED)

            with pytest.raises(ConnectionLost) as info:
                async with asyncio.timeout(5):
                    await reading

            assert info.value.reason is CloseReason.OVERLOADED
            await conn.close()
            assert clock.pending_timers == 0

    async def test_a_peer_that_reads_gets_what_was_sent_before(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn, reading = await self.stuck(a, b, clock)
            written = conn._written

            conn.abort()
            b.writer.transport.resume_reading()  # type: ignore[attr-defined]

            async with asyncio.timeout(5):
                assert len(await b.reader.read()) == written
                await reading

            await conn.close()
            assert clock.pending_timers == 0


class TestProtocolViolations:
    async def test_frame_over_the_limit_closes_the_connection(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn = connection(a, clock, decoder=Decoder(ProtocolLimits(peer_frame=100)))

            b.writer.write(struct.pack('<I', 101) + b'x' * 101)
            await b.writer.drain()

            with pytest.raises(ConnectionLost) as info:
                await conn.receive()
            assert info.value.reason is CloseReason.PROTOCOL_ERROR
            await conn.close()

    async def test_four_gigabyte_announcement_closes_without_reading_the_body(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn = connection(a, clock)

            b.writer.write(struct.pack('<I', 0xFFFFFFFF))
            await b.writer.drain()

            with pytest.raises(ConnectionLost):
                await conn.receive()
            await conn.close()

    async def test_inflating_past_the_limit_closes_the_connection(self, clock: ManualClock):
        bomb = zlib.compress(b'\0' * 100_000)
        frame = uint32(4 + len(bomb)).serialize() + uint32(5).serialize() + bomb
        async with socket_pair() as (a, b):
            conn = connection(a, clock, decoder=Decoder(ProtocolLimits(max_decompressed=1000)))

            b.writer.write(frame)
            await b.writer.drain()

            with pytest.raises(ConnectionLost) as info:
                await conn.receive()
            assert info.value.reason is CloseReason.PROTOCOL_ERROR
            await conn.close()

    async def test_a_message_that_cannot_be_decoded_is_skipped(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn = connection(a, clock)
            unknown = uint32(4).serialize() + uint32(9999).serialize()
            b.writer.write(unknown + PeerUserInfoRequest.Request().serialize())
            await b.writer.drain()

            assert await conn.receive() == PeerUserInfoRequest.Request()
            assert conn.close_reason is None
            await conn.close()

    async def test_a_stream_that_ends_inside_a_frame(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            conn = connection(a, clock)
            b.writer.write(struct.pack('<I', 100) + b'x' * 10)
            await b.writer.drain()
            b.writer.close()

            with pytest.raises(ConnectionLost) as info:
                await conn.receive()
            assert info.value.reason is CloseReason.READ_ERROR
            await conn.close()

    async def test_the_init_messages_are_not_read_by_a_connection(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            with pytest.raises(ValueError):
                connection(a, clock, kind=Channel.PEER_INIT)


class TestBackPressure:
    async def test_send_nowait_refuses_when_the_peer_does_not_read(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, high_water=1)
            message = PeerPlaceInQueueRequest.Request('x' * 500_000)

            with pytest.raises(ConnectionOverloaded) as info:
                for _ in range(200):  # the kernel takes a few MB, then it piles up here
                    conn.send_nowait(message)

            assert info.value.reason is CloseReason.OVERLOADED
            assert conn.buffered > 1
            await close_by_timeout(conn, clock)

    async def test_a_send_that_does_not_drain_times_out(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, write_timeout=5)
            message = PeerPlaceInQueueRequest.Request('x' * 500_000)

            async def flood() -> None:
                while True:
                    await conn.send(message)

            await times_out(asyncio.create_task(flood()), clock, 5)
            await close_by_timeout(conn, clock)


class TestSlowPeer:
    """A large message for a peer that reads slowly"""

    DATA = PeerPlaceInQueueRequest.Request('x' * 30_000_000).serialize()

    @pytest.mark.parametrize('obfuscated', [False, True])
    async def test_it_has_the_time_that_it_needs(self, clock: ManualClock, obfuscated: bool):
        async with socket_pair() as (a, b):
            conn = connection(a, clock, read_timeout=60, obfuscated=obfuscated)
            sending = asyncio.ensure_future(conn.send_serialized(self.DATA))
            received = bytearray()
            size = len(self.DATA) + (obfuscation.KEY_SIZE if obfuscated else 0)
            await let_the_loop_run()

            # Minutes, with something in each of them
            while len(received) < size:
                before = conn.buffered
                while len(received) < size and (conn.buffered == before or not before):
                    data = await b.reader.read(1_000_000)
                    assert data, f"closed after {len(received)} bytes : {conn.close_reason}"
                    received += data

                await clock.advance(50)
                assert conn.close_reason is None or not conn.buffered

            await sending
            data = obfuscation.decode(bytes(received)) if obfuscated else bytes(received)
            assert data == self.DATA
            await conn.close()

    @pytest.mark.parametrize('size', [100, 1_000_000])
    async def test_a_large_one_is_obfuscated_in_a_thread(
        self, clock: ManualClock, monkeypatch: pytest.MonkeyPatch, size: int
    ):
        """And whether it may still be sent is asked after that"""
        encode = obfuscation.encode
        done: list[bool] = []

        def noted(data: bytes) -> bytes:
            done.append(threading.current_thread() is threading.main_thread())
            return encode(data)

        def valid() -> bool:
            assert len(done) == 1
            return False

        async with socket_pair() as (a, _):
            conn = connection(a, clock, obfuscated=True)
            monkeypatch.setattr(obfuscation, 'encode', noted)

            assert not await conn.send_serialized(b'x' * size, valid=valid)

            assert done == [size == 100]
            await conn.close()

    @pytest.mark.parametrize('ends', ['sent', 'not valid', 'cancelled', 'failed', 'closed'])
    async def test_what_comes_while_it_is_obfuscated_goes_after_it(
        self, clock: ManualClock, monkeypatch: pytest.MonkeyPatch, ends: str
    ):
        """And it is sent also when the large one is not"""
        encode, busy, go_on = obfuscation.encode, threading.Event(), threading.Event()

        def slow(data: bytes) -> bytes:
            if data is self.DATA:
                busy.set()
                assert go_on.wait(10)
                if ends == 'failed':
                    raise MemoryError

            return encode(data)

        monkeypatch.setattr(obfuscation, 'encode', slow)
        small = [PeerPlaceInQueueRequest.Request(name) for name in ('one', 'two', 'three')]
        async with socket_pair() as (a, b):
            conn, peer = connection(a, clock, obfuscated=True), connection(b, clock, obfuscated=True)
            sending = asyncio.ensure_future(conn.send_serialized(self.DATA, valid=lambda: ends != 'not valid'))
            await eventually(busy.is_set)
            conn.send_nowait(small[0])
            other = asyncio.ensure_future(conn.send(small[1]))
            await let_the_loop_run()
            assert conn.buffered > 0 and conn._writer.transport.get_write_buffer_size() == 0
            assert not other.done()
            if ends == 'cancelled':
                sending.cancel()
            elif ends == 'closed':
                conn.abort()

            go_on.set()
            if ends == 'closed':
                for task in (sending, other):
                    with pytest.raises(ConnectionLost):
                        await task

                assert await peer.receive() is None
                assert conn.buffered == 0

            else:
                received = [await peer.receive()] if ends == 'sent' else []
                assert [message.serialize() for message in received if message] == [self.DATA] * len(received)
                conn.send_nowait(small[2])
                assert [await peer.receive() for _ in small] == small
                outcome, _ = await asyncio.gather(sending, other, return_exceptions=True)
                if ends in ('sent', 'not valid'):
                    assert outcome is (ends == 'sent')
                else:
                    assert isinstance(outcome, asyncio.CancelledError if ends == 'cancelled' else MemoryError)

            await conn.close()
            await peer.close()

    async def test_it_is_given_up_when_nothing_is_taken(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, read_timeout=60)

            async def flood() -> None:
                # Windows takes the first message whole, whatever its size
                while True:
                    await conn.send_serialized(self.DATA)

            await times_out(asyncio.ensure_future(flood()), clock, 61)
            await close_by_timeout(conn, clock)


class WholeWrites:
    """A writer that tells what the one of Windows does: a write is there
    until all of it was sent, and what comes meanwhile is the next write
    """

    LOW, HIGH = 16 * 1024, 64 * 1024

    def __init__(self) -> None:
        self.transport = self
        self.received = bytearray()
        self.pending = b''
        self.taken = 0
        self.following = bytearray()
        self.closing = False
        self._room = asyncio.Event()
        self._room.set()

    def get_extra_info(self, name: str) -> None:
        return None

    def get_write_buffer_size(self) -> int:
        return len(self.pending) + len(self.following)

    def write(self, data: bytes) -> None:
        if self.pending:
            self.following += data
        else:
            self.pending = bytes(data)

        if self.get_write_buffer_size() > self.HIGH:
            self._room.clear()

    def take(self, count: int) -> None:
        """The peer reads"""
        while count and self.pending:
            part = self.pending[self.taken : self.taken + count]
            self.received += part
            self.taken += len(part)
            count -= len(part)
            if self.taken == len(self.pending):
                self.pending, self.following, self.taken = bytes(self.following), bytearray(), 0

        if self.get_write_buffer_size() <= self.LOW:
            self._room.set()

    async def drain(self) -> None:
        await self._room.wait()

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.closing = True

    def abort(self) -> None:
        self.closing = True

    async def wait_closed(self) -> None:
        pass


class TestWholeWrites:
    """A large message where progress inside a write cannot be seen"""

    DATA = PeerPlaceInQueueRequest.Request('x' * 1_000_000).serialize()
    SMALL = [PeerPlaceInQueueRequest.Request(name) for name in ('one', 'two', 'three')]

    @pytest.fixture
    def writer(self) -> WholeWrites:
        return WholeWrites()

    @pytest_asyncio.fixture
    async def conn(self, writer: WholeWrites, clock: ManualClock) -> AsyncIterator[MessageConnection]:
        conn = connection(Streams(asyncio.StreamReader(), writer), clock, read_timeout=60)  # type: ignore[arg-type]
        yield conn
        await conn.close()

    async def test_a_slow_peer_gets_all_of_it(self, conn: MessageConnection, writer: WholeWrites, clock: ManualClock):
        # Something else is on its way, so nothing of it is taken at once
        conn.send_nowait(self.SMALL[0])
        sending = asyncio.ensure_future(conn.send_serialized(self.DATA))
        minutes = 0
        while not sending.done():
            await clock.advance(50)
            assert conn.close_reason is None
            writer.take(80_000)
            minutes += 1

        await sending
        writer.take(10**9)
        assert minutes > 10
        assert writer.received == self.SMALL[0].serialize() + self.DATA
        assert conn.buffered == 0
        await conn.close()

    async def test_one_that_is_not_valid_when_its_turn_comes(
        self, conn: MessageConnection, writer: WholeWrites, clock: ManualClock
    ):
        asked: list[bool] = []

        def valid() -> bool:
            asked.append(True)
            return False

        first = asyncio.ensure_future(conn.send_serialized(self.DATA))
        await let_the_loop_run()
        second = asyncio.ensure_future(conn.send_serialized(self.DATA, valid=valid))
        await let_the_loop_run()
        assert not asked

        while not first.done():
            writer.take(10**9)
            await let_the_loop_run()

        assert (await first, await second) == (True, False)
        conn.send_nowait(self.SMALL[0])
        writer.take(10**9)
        assert writer.received == self.DATA + self.SMALL[0].serialize()
        await conn.close()

    async def test_what_comes_meanwhile_goes_after_it(
        self, conn: MessageConnection, writer: WholeWrites, clock: ManualClock
    ):
        sending = asyncio.ensure_future(conn.send_serialized(self.DATA))
        await let_the_loop_run()
        other = asyncio.ensure_future(conn.send(self.SMALL[0]))
        large = asyncio.ensure_future(conn.send_serialized(self.DATA))
        await let_the_loop_run()
        conn.send_nowait(self.SMALL[1])
        assert conn.buffered > len(self.DATA)
        assert not other.done()

        while not large.done():
            writer.take(80_000)
            await let_the_loop_run()

        conn.send_nowait(self.SMALL[2])
        await asyncio.gather(sending, other, large)
        writer.take(10**9)
        one, two, three = [message.serialize() for message in self.SMALL]
        assert writer.received == self.DATA + one + two + self.DATA + three
        assert conn.buffered == 0
        await conn.close()

    async def test_a_peer_that_takes_nothing(self, conn: MessageConnection, writer: WholeWrites, clock: ManualClock):
        sending = asyncio.ensure_future(conn.send_serialized(self.DATA))
        await let_the_loop_run()
        other = asyncio.ensure_future(conn.send(self.SMALL[0]))
        await clock.advance(61)

        for task in (sending, other):
            with pytest.raises(ConnectionLost) as info:
                await task
            assert info.value.reason is CloseReason.TIMEOUT

    async def test_there_is_an_end_to_what_waits_for_a_large_message(self, conn: MessageConnection):
        sending = asyncio.ensure_future(conn.send_serialized(self.DATA))
        await let_the_loop_run()
        waiting = []
        with pytest.raises(ConnectionOverloaded):
            for _ in range(100):
                task = asyncio.ensure_future(conn.send(PeerPlaceInQueueRequest.Request('x' * 100_000)))
                waiting.append(task)
                await let_the_loop_run()
                if task.done():
                    await task

        assert 5 < len(waiting) < 20
        for task in (sending, *waiting):
            task.cancel()

        await asyncio.gather(sending, *waiting, return_exceptions=True)

    async def test_half_a_message_ends_the_connection(self, conn: MessageConnection, writer: WholeWrites):
        sending = asyncio.ensure_future(conn.send_serialized(self.DATA))
        await let_the_loop_run()
        conn.send_nowait(self.SMALL[0])

        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending

        assert conn.close_reason is CloseReason.REQUESTED
        writer.take(10**9)
        assert self.SMALL[0].serialize() not in writer.received


class TestFrameMemory:
    """Frames that are read are held against the budget until they are decoded"""

    async def test_a_reader_waits_for_memory_before_it_reads_the_body(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            decoder = Decoder(frame_memory=100)
            left, right = connection(b, clock), connection(a, clock, decoder=decoder, budget=decoder.frames)
            await decoder.frames.reserve(100)  # all the memory is taken

            await left.send(PeerPlaceInQueueRequest.Request('hello'))
            receiving = asyncio.ensure_future(right.receive())
            await eventually(lambda: decoder.frames.waiting == 1)

            assert not receiving.done()
            assert decoder.frames.used == 100

            decoder.frames.release(100)
            assert await receiving == PeerPlaceInQueueRequest.Request('hello')
            assert decoder.frames.used == 0
            assert decoder.frames.waiting == 0
            await left.close()
            await right.close()

    async def test_the_memory_is_given_back_when_the_frame_could_not_be_decoded(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            decoder = Decoder()
            conn = connection(a, clock, decoder=decoder, budget=decoder.frames)
            frame = struct.pack('<I', 5) + struct.pack('<I', 9999) + b'\x00'  # unknown message code
            b.writer.write(frame + PeerUserInfoRequest.Request().serialize())

            assert await conn.receive() == PeerUserInfoRequest.Request()

            assert decoder.frames.used == 0
            await conn.close()

    async def test_the_memory_is_given_back_when_the_stream_ends_in_the_frame(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            decoder = Decoder()
            conn = connection(a, clock, decoder=decoder, budget=decoder.frames)
            b.writer.write(struct.pack('<I', 1000) + b'\x00' * 10)
            await b.writer.drain()
            b.writer.close()

            with pytest.raises(ConnectionLost):
                await conn.receive()

            assert decoder.frames.used == 0
            await conn.close()

    async def test_the_memory_is_given_back_when_the_reader_is_cancelled(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            decoder = Decoder(frame_memory=100)
            conn = connection(a, clock, decoder=decoder, budget=decoder.frames)
            b.writer.write(struct.pack('<I', 1000) + b'\x00' * 10)
            receiving = asyncio.ensure_future(conn.receive())
            await eventually(lambda: decoder.frames.used == 1000)

            receiving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await receiving

            assert decoder.frames.used == 0
            await conn.close()

    async def test_waiting_for_memory_is_not_idling(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            decoder = Decoder(frame_memory=100)
            conn = connection(a, clock, decoder=decoder, budget=decoder.frames, read_timeout=60)
            await decoder.frames.reserve(100)
            b.writer.write(PeerUserInfoRequest.Request().serialize())
            receiving = asyncio.ensure_future(conn.receive())
            await eventually(lambda: decoder.frames.waiting == 1)

            await clock.advance(300)  # five times the idle timeout
            assert conn.close_reason is None

            decoder.frames.release(100)
            assert await receiving == PeerUserInfoRequest.Request()
            await conn.close()

    async def test_a_connection_without_a_budget_is_not_held_to_one(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            decoder = Decoder(frame_memory=1)
            left, right = connection(b, clock), connection(a, clock, decoder=decoder)

            await left.send(PeerPlaceInQueueRequest.Request('hello'))

            assert await right.receive() == PeerPlaceInQueueRequest.Request('hello')
            assert decoder.frames.used == 0
            await left.close()
            await right.close()


class TestLargeFrames:
    async def test_a_large_frame_that_keeps_arriving_is_not_idle(self, clock: ManualClock):
        message = PeerPlaceInQueueRequest.Request('x' * (FRAME_PROGRESS_SIZE * 3))
        data = message.serialize()
        async with socket_pair() as (a, b):
            conn = connection(a, clock, read_timeout=60)
            receiving = asyncio.ensure_future(conn.receive())

            # The whole transfer takes much longer than the timeout, but
            # something arrives all the time
            step = len(data) // 6
            for index in range(6):
                b.writer.write(data[index * step : (index + 1) * step] if index < 5 else data[index * step :])
                await b.writer.drain()
                await let_the_loop_run()
                await clock.advance(25)
            assert conn.close_reason is None

            assert await receiving == message
            await conn.close()

    async def test_a_frame_that_stops_arriving_is_idle(self, clock: ManualClock):
        message = PeerPlaceInQueueRequest.Request('x' * (FRAME_PROGRESS_SIZE * 3))
        async with socket_pair() as (a, b):
            conn = connection(a, clock, read_timeout=60)
            receiving = asyncio.ensure_future(conn.receive())
            b.writer.write(message.serialize()[: FRAME_PROGRESS_SIZE + 100])
            await b.writer.drain()
            await let_the_loop_run()

            await clock.advance(60)

            with pytest.raises(ConnectionLost) as info:
                await receiving
            assert info.value.reason is CloseReason.TIMEOUT
            await conn.close()


class TestCloseWithUnsentData:
    async def test_the_socket_is_dropped_when_the_peer_does_not_read(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = connection(a, clock, high_water=10**9)
            for _ in range(128):  # far more than the kernel takes for a peer that does not read
                conn.send_nowait(PeerPlaceInQueueRequest.Request('x' * 500_000))
            assert conn.buffered > 10**7

            await close_by_timeout(conn, clock)

            assert a.writer.transport.is_closing()
            assert a.writer.transport.get_write_buffer_size() == 0
            assert conn.close_reason is CloseReason.REQUESTED

    async def test_a_file_connection_drops_the_socket_too(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            conn = file_connection(a, clock)
            # Many writes: one big write is handed to the OS in one go on Windows,
            # and the later ones wait in the buffer behind the one in flight
            for _ in range(100):
                a.writer.write(b'x' * 500_000)
            assert a.writer.transport.get_write_buffer_size() > 10**7

            await close_by_timeout(conn, clock)

            assert a.writer.transport.get_write_buffer_size() == 0


class CountingLimiter:
    """A limiter that hands out small chunks and counts how often it is asked"""

    def __init__(self, chunk: int) -> None:
        self.chunk = chunk
        self.asked = 0
        self.returned = 0

    async def take_tokens(self) -> int:
        self.asked += 1
        return self.chunk

    def add_tokens(self, amount: int) -> None:
        self.returned += amount


class StubLimits:
    def __init__(self, upload, download) -> None:
        self.upload = upload
        self.download = download


class MemorySink:
    def __init__(self) -> None:
        self.data = bytearray()

    async def write(self, data: bytes, /) -> int:
        self.data.extend(data)
        return len(data)


class MemorySource:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    async def read(self, size: int, /) -> bytes:
        chunk = self.data[self.pos : self.pos + size]
        self.pos += len(chunk)
        return chunk


def file_connection(streams: Streams, clock: ManualClock, limits=None, **kwargs) -> FileConnection:
    limits = limits or RateLimits(ConfigView.fixed(LimitsConfig()), clock)
    return FileConnection(streams.reader, streams.writer, username='alice', limits=limits, clock=clock, **kwargs)


class TestFileConnection:
    async def test_ticket_and_offset(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            uploader, downloader = file_connection(a, clock), file_connection(b, clock)

            await uploader.send_ticket(0xFFFFFFFF)
            assert await downloader.read_ticket(5) == 0xFFFFFFFF
            await downloader.send_offset(2**40)
            assert await uploader.read_offset() == 2**40
            await uploader.close()
            await downloader.close()

    async def test_the_file_arrives_in_chunks_and_progress_is_reported(self, clock: ManualClock):
        data = bytes(range(256)) * 100
        async with socket_pair() as (a, b):
            limiter = CountingLimiter(1000)
            sender = file_connection(a, clock, StubLimits(CountingLimiter(1000), CountingLimiter(1000)))
            receiver = file_connection(b, clock, StubLimits(CountingLimiter(1000), limiter))
            sink, progress = MemorySink(), []

            await asyncio.gather(
                sender.send_from(MemorySource(data), len(data), lambda n: None),
                receiver.receive_into(sink, len(data), progress.append),
            )

            assert bytes(sink.data) == data
            assert sum(progress) == len(data)
            assert max(progress) <= 1000
            assert limiter.asked >= len(data) // 1000  # the limiter was asked for every chunk
            await sender.close()
            await receiver.close()

    async def test_the_limiter_is_looked_up_for_every_chunk(self, clock: ManualClock):
        data = b'x' * 3000
        async with socket_pair() as (a, b):
            first, second = CountingLimiter(1000), CountingLimiter(1000)
            limits = StubLimits(CountingLimiter(1000), first)
            sender = file_connection(a, clock)
            receiver = file_connection(b, clock, limits)
            sink = MemorySink()

            task = asyncio.gather(
                sender.send_from(MemorySource(data), len(data), lambda n: None),
                receiver.receive_into(sink, len(data), lambda n: setattr(limits, 'download', second)),
            )
            await task

            assert first.asked >= 1 and second.asked >= 1
            await sender.close()
            await receiver.close()

    async def test_tokens_that_were_not_used_are_given_back(self, clock: ManualClock):
        data = b'x' * 2500
        async with socket_pair() as (a, b):
            down, up = CountingLimiter(1000), CountingLimiter(1000)
            sender = file_connection(a, clock, StubLimits(up, CountingLimiter(1000)))
            receiver = file_connection(b, clock, StubLimits(CountingLimiter(1000), down))

            await asyncio.gather(
                sender.send_from(MemorySource(data), len(data), lambda n: None),
                receiver.receive_into(MemorySink(), len(data), lambda n: None),
            )

            # What is taken and not transferred comes back: the last chunk is 500 bytes
            assert down.asked * 1000 - down.returned == len(data)
            assert up.asked * 1000 - up.returned == len(data)
            await sender.close()
            await receiver.close()

    async def test_tokens_come_back_when_the_stream_fails(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            limiter = CountingLimiter(1000)
            receiver = file_connection(b, clock, StubLimits(CountingLimiter(1000), limiter))
            a.writer.close()

            with pytest.raises(ConnectionLost):
                await receiver.receive_into(MemorySink(), 100, lambda n: None)

            assert limiter.asked == 1
            assert limiter.returned == 1000
            await receiver.close()

    async def test_the_stream_ending_inside_the_file(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            receiver = file_connection(b, clock)
            a.writer.write(b'x' * 10)
            await a.writer.drain()
            a.writer.close()

            with pytest.raises(ConnectionLost) as info:
                await receiver.receive_into(MemorySink(), 100, lambda n: None)

            assert info.value.reason is CloseReason.EOF
            await receiver.close()

    async def test_a_stalled_transfer_times_out(self, clock: ManualClock):
        async with socket_pair() as (_, b):
            receiver = file_connection(b, clock, transfer_timeout=30)
            task = asyncio.create_task(receiver.receive_into(MemorySink(), 100, lambda n: None))
            await clock.settle()

            await clock.advance(30)

            with pytest.raises(ConnectionLost) as info:
                await task
            assert info.value.reason is CloseReason.TIMEOUT
            await receiver.close()

    async def test_no_ticket_in_time(self, clock: ManualClock):
        async with socket_pair() as (_, b):
            receiver = file_connection(b, clock)
            task = asyncio.create_task(receiver.read_ticket(5))
            await clock.settle()

            await clock.advance(5)

            with pytest.raises(ConnectionLost) as info:
                await task
            assert info.value.reason is CloseReason.TIMEOUT
            await receiver.close()

    async def test_a_source_that_ends_early(self, clock: ManualClock):
        async with socket_pair() as (a, _):
            sender = file_connection(a, clock)

            with pytest.raises(EOFError):
                await sender.send_from(MemorySource(b'abc'), 10, lambda n: None)

            await sender.close()

    async def test_sending_to_a_closed_peer_fails(self, clock: ManualClock):
        async with socket_pair() as (a, b):
            sender = file_connection(a, clock)
            b.writer.close()
            await b.writer.wait_closed()

            with pytest.raises(ConnectionLost):
                for _ in range(100):
                    await sender.send_from(MemorySource(b'x' * 100_000), 100_000, lambda n: None)

            await sender.close()
