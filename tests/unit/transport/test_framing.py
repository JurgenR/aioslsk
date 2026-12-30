"""Reading frames from a stream"""

import asyncio
import struct

import pytest

from aioslsk._transport.constants import FRAME_PROGRESS_SIZE
from aioslsk._transport.framing import read_frame
from aioslsk.protocol import obfuscation
from aioslsk.protocol.codec import DEFAULT_LIMITS, Channel, ProtocolLimits
from aioslsk.protocol.errors import FrameTooLargeError, IncompleteFrameError
from aioslsk.protocol.messages import Login, PeerInit, PeerUserInfoRequest, Ping


def stream(data: bytes, *, eof: bool = True) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


class RecordingReader:
    """A reader that hands out what it has and records what was asked for"""

    def __init__(self, data: bytes) -> None:
        self._reader = stream(data)
        self.requests: list[int] = []

    async def readexactly(self, n: int, /) -> bytes:
        self.requests.append(n)
        return await self._reader.readexactly(n)


class TestReadFrame:
    async def test_reads_one_frame_at_a_time(self):
        data = Ping.Request().serialize() + PeerUserInfoRequest.Request().serialize()
        reader = stream(data)

        first = await read_frame(reader, Channel.SERVER)
        second = await read_frame(reader, Channel.PEER)

        assert first == Ping.Request().serialize()
        assert second == PeerUserInfoRequest.Request().serialize()
        assert await read_frame(reader, Channel.PEER) is None

    async def test_returns_none_when_the_stream_ends_between_frames(self):
        assert await read_frame(stream(b''), Channel.SERVER) is None

    @pytest.mark.parametrize('cut', [1, 2, 3])
    async def test_stream_that_ends_inside_the_header_is_incomplete(self, cut: int):
        with pytest.raises(IncompleteFrameError) as info:
            await read_frame(stream(Ping.Request().serialize()[:cut]), Channel.SERVER)

        assert info.value.received == cut

    async def test_stream_that_ends_inside_the_body_is_incomplete(self):
        frame = Login.Request('alice', 'secret', 160, 'x' * 32, 1).serialize()

        with pytest.raises(IncompleteFrameError):
            await read_frame(stream(frame[:-5]), Channel.SERVER)

    @pytest.mark.parametrize('channel', list(Channel))
    async def test_length_over_the_limit_is_refused_before_the_body_is_read(self, channel: Channel):
        limit = DEFAULT_LIMITS.frame_limit(channel)
        reader = RecordingReader(struct.pack('<I', limit + 1) + b'x' * 100)

        with pytest.raises(FrameTooLargeError) as info:
            await read_frame(reader, channel)

        assert reader.requests == [4]  # only the header was asked for
        assert info.value.length == limit + 1
        assert info.value.limit == limit

    @pytest.mark.parametrize('channel', list(Channel))
    async def test_four_gigabyte_announcement_is_refused(self, channel: Channel):
        reader = RecordingReader(struct.pack('<I', 0xFFFFFFFF))

        with pytest.raises(FrameTooLargeError):
            await read_frame(reader, channel)

        assert reader.requests == [4]

    async def test_length_at_the_limit_is_accepted(self):
        limits = ProtocolLimits(server_frame=100)
        frame = struct.pack('<I', 100) + b'\x00' * 100

        assert await read_frame(stream(frame), Channel.SERVER, limits=limits) == frame

        with pytest.raises(FrameTooLargeError):
            await read_frame(stream(struct.pack('<I', 101) + b'\x00' * 101), Channel.SERVER, limits=limits)

    async def test_limits_differ_per_channel(self):
        limits = ProtocolLimits(server_frame=10, distributed_frame=20, peer_frame=30, peer_init_frame=5)
        frame = struct.pack('<I', 15) + b'\x00' * 15

        with pytest.raises(FrameTooLargeError):
            await read_frame(stream(frame), Channel.SERVER, limits=limits)
        with pytest.raises(FrameTooLargeError):
            await read_frame(stream(frame), Channel.PEER_INIT, limits=limits)
        assert await read_frame(stream(frame), Channel.DISTRIBUTED, limits=limits) == frame
        assert await read_frame(stream(frame), Channel.PEER, limits=limits) == frame


class TestObfuscatedFrames:
    async def test_obfuscated_frame_is_read_as_the_plain_frame(self):
        frame = PeerInit.Request('alice', 'P', 0).serialize()
        wire = obfuscation.encode(frame, key=b'\x01\x02\x03\x04')

        assert wire != frame
        assert await read_frame(stream(wire), Channel.PEER_INIT, obfuscated=True) == frame

    async def test_back_to_back_obfuscated_frames(self):
        frames = [Ping.Request().serialize(), Login.Request('alice', 'pw', 160, 'x' * 32, 1).serialize()]
        wire = b''.join(obfuscation.encode(frame) for frame in frames)
        reader = stream(wire)

        assert await read_frame(reader, Channel.SERVER, obfuscated=True) == frames[0]
        assert await read_frame(reader, Channel.SERVER, obfuscated=True) == frames[1]

    async def test_obfuscated_length_over_the_limit_is_refused(self):
        wire = obfuscation.encode(struct.pack('<I', 0xFFFFFFFF), key=b'\x09\x08\x07\x06')
        reader = RecordingReader(wire)

        with pytest.raises(FrameTooLargeError):
            await read_frame(reader, Channel.PEER, obfuscated=True)

        assert reader.requests == [8]


class TestReaderThatStalls:
    """A peer that sends part of a frame and then nothing

    The read waits and can be given up on without leaving anything behind. The
    handshake timeout belongs to the transport, this is what it will cancel
    """

    async def test_stalled_header(self, clock):
        reader = stream(b'\x10\x00', eof=False)

        task = asyncio.create_task(clock.wait_for(read_frame(reader, Channel.PEER_INIT), 10))
        await clock.advance(10)

        with pytest.raises(TimeoutError):
            await task

    async def test_stalled_body(self, clock):
        reader = stream(struct.pack('<I', 100) + b'\x00' * 10, eof=False)

        task = asyncio.create_task(clock.wait_for(read_frame(reader, Channel.PEER_INIT), 10))
        await clock.advance(10)

        with pytest.raises(TimeoutError):
            await task

    async def test_nothing_at_all(self, clock):
        task = asyncio.create_task(clock.wait_for(read_frame(stream(b'', eof=False), Channel.SERVER), 10))
        await clock.advance(10)

        with pytest.raises(TimeoutError):
            await task


class TestAdmissionAndProgress:
    async def test_admission_comes_after_the_header_and_before_the_body(self):
        reader = RecordingReader(struct.pack('<I', 6) + b'\x00' * 6)
        seen: list[tuple[int, list[int]]] = []

        async def admit(length: int) -> None:
            seen.append((length, list(reader.requests)))

        await read_frame(reader, Channel.PEER, admit=admit)

        assert seen == [(6, [4])]  # the body had not been asked for
        assert reader.requests == [4, 6]

    async def test_a_frame_that_is_too_large_is_never_admitted(self):
        reader = RecordingReader(struct.pack('<I', DEFAULT_LIMITS.peer_frame + 1))
        admitted: list[int] = []

        async def admit(length: int) -> None:
            admitted.append(length)

        with pytest.raises(FrameTooLargeError):
            await read_frame(reader, Channel.PEER, admit=admit)

        assert admitted == []

    async def test_a_large_body_is_read_in_pieces_with_progress(self):
        length = FRAME_PROGRESS_SIZE * 2 + 10
        reader = RecordingReader(struct.pack('<I', length) + b'\x01' * length)
        calls: list[int] = []

        frame = await read_frame(reader, Channel.PEER, progress=lambda: calls.append(len(calls)))

        assert frame == struct.pack('<I', length) + b'\x01' * length
        assert reader.requests == [4, FRAME_PROGRESS_SIZE, FRAME_PROGRESS_SIZE, 10]
        assert len(calls) == 3

    async def test_a_small_body_is_read_at_once(self):
        reader = RecordingReader(struct.pack('<I', 6) + b'\x00' * 6)

        await read_frame(reader, Channel.PEER, progress=lambda: None)

        assert reader.requests == [4, 6]

    async def test_the_stream_ending_inside_a_large_body(self):
        length = FRAME_PROGRESS_SIZE * 2
        reader = RecordingReader(struct.pack('<I', length) + b'\x01' * (FRAME_PROGRESS_SIZE + 5))

        with pytest.raises(IncompleteFrameError) as info:
            await read_frame(reader, Channel.PEER, progress=lambda: None)

        assert info.value.received == FRAME_PROGRESS_SIZE + 5
