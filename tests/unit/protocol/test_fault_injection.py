"""Protocol fault injection

Truncated and oversized frames, wrong length prefixes, zip bombs, huge
counts, invalid UTF-8, unknown codes. Whatever arrives, decoding ends in a
message or a ``ProtocolError``: no other exception type, and no allocation
that follows the announced size instead of the real one. Each limit has its
own error, so the transport can close the connection that sent it

Handshakes that never finish are in ``test_codec.py``, the number of
half-open connections is the transport's
"""

import random
import struct
import tracemalloc
import zlib

import pytest

from aioslsk.protocol import codec
from aioslsk.protocol.codec import Channel, ProtocolLimits
from aioslsk.protocol.errors import (
    DecompressedTooLargeError,
    ElementCountError,
    LimitExceededError,
    MalformedMessageError,
    ProtocolError,
)
from aioslsk.protocol.messages import (
    GetUserStatus,
    PeerSharesReply,
    PrivilegedUsers,
    RoomList,
    RoomTickers,
)
from aioslsk.protocol.primitives import (
    DirectoryData,
    FileData,
    MessageDataclass,
    decompress_limited,
    uint32,
)

from .samples import build, decode, sample_params

MIB = 1024 * 1024


def refit_length(frame: bytes) -> bytes:
    """Write the true length into the prefix, so the body is what is tested"""
    if len(frame) < 4:
        return frame
    return struct.pack('<I', len(frame) - 4) + frame[4:]


def frame_of(message_id: int, payload: bytes) -> bytes:
    return struct.pack('<II', 4 + len(payload), message_id) + payload


def peak_memory(fn) -> int:
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        try:
            fn()
        except ProtocolError:
            pass
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize('channel, from_server, cls', sample_params())
class TestEveryMessage:
    def test_truncated_body_is_a_message_or_a_protocol_error(
        self, channel: Channel, from_server: bool, cls: type[MessageDataclass]
    ):
        """Cut off at every byte, with the length prefix fixed up

        Messages that end in optional fields may decode at a field boundary:
        the point is that nothing else is raised
        """
        frame = build(cls).serialize(compress=False)

        for cut in range(len(frame)):
            try:
                decode(channel, from_server, refit_length(frame[:cut]))
            except ProtocolError:
                pass

    def test_cut_short_frame_with_its_old_length_is_malformed(
        self, channel: Channel, from_server: bool, cls: type[MessageDataclass]
    ):
        frame = build(cls).serialize()

        with pytest.raises(MalformedMessageError):
            decode(channel, from_server, frame[:-1])

    def test_length_prefix_that_is_too_large_or_too_small_is_malformed(
        self, channel: Channel, from_server: bool, cls: type[MessageDataclass]
    ):
        frame = build(cls).serialize()
        (length,) = struct.unpack_from('<I', frame)

        for wrong in (length + 1, length - 1, 0, 0xFFFFFFFF):
            with pytest.raises(ProtocolError):
                decode(channel, from_server, struct.pack('<I', wrong) + frame[4:])

    def test_random_damage_is_a_message_or_a_protocol_error(
        self, channel: Channel, from_server: bool, cls: type[MessageDataclass]
    ):
        rng = random.Random(f'{cls.__qualname__}')
        frame = bytearray(build(cls).serialize())

        for _ in range(60):
            damaged = bytearray(frame)
            for _ in range(rng.randint(1, 4)):
                position = rng.randrange(4 + len(cls.MESSAGE_ID.serialize()), len(damaged)) if len(damaged) > 8 else 4
                damaged[position % len(damaged)] = rng.randrange(256)
            try:
                decode(channel, from_server, bytes(damaged))
            except ProtocolError:
                pass


class TestLargestListing:
    """A shares reply must fit the limits at the size of the largest real one

    The largest known listing has 1.4 million files. A tenth of that is built
    here with names that compress badly, and the sizes are scaled up. The tool
    ``tools/protocol_limits.py`` measures the full size
    """

    FILES = 140_000
    SCALE = 10
    DIRECTORIES = 11_666

    def test_scaled_listing_fits_the_limits(self):
        rng = random.Random(1)
        words = [
            ''.join(rng.choices('abcdefghijklmnopqrstuvwxyz0123456789 ', k=rng.randint(8, 40))) for _ in range(5000)
        ]
        directories = [
            DirectoryData(
                name=f'@@abcde\\Music\\{rng.choice(words)}\\{rng.choice(words)}\\{index}',
                files=[
                    FileData(1, f'{rng.choice(words)} {rng.getrandbits(32):08x}.mp3', rng.getrandbits(26), 'mp3', [])
                    for _ in range(self.FILES // self.DIRECTORIES + 1)
                ],
            )
            for index in range(self.DIRECTORIES)
        ]
        frame = PeerSharesReply.Request(directories=directories).serialize()

        limits = ProtocolLimits()
        assert len(frame) * self.SCALE < limits.peer_frame
        inflated = len(zlib.decompress(frame[8:]))
        assert inflated * self.SCALE < limits.max_decompressed

        # The decode of the whole frame stays inside the limits
        decoded = codec.decode_peer(frame)
        assert isinstance(decoded, PeerSharesReply.Request)
        assert len(decoded.directories) == self.DIRECTORIES


class TestHugeCounts:
    """The count is checked against the bytes left, before allocating"""

    def test_array_count_larger_than_the_message(self):
        frame = frame_of(PrivilegedUsers.Response.MESSAGE_ID, struct.pack('<I', 0xFFFFFFFF))

        with pytest.raises(ElementCountError) as info:
            codec.decode_server_response(frame)

        assert info.value.count == 0xFFFFFFFF
        assert info.value.available == 0

    def test_count_that_is_only_one_too_many(self):
        # Two strings fit, three announced
        payload = struct.pack('<I', 3) + struct.pack('<I', 0) * 2
        frame = frame_of(PrivilegedUsers.Response.MESSAGE_ID, payload)

        with pytest.raises(ElementCountError):
            codec.decode_server_response(frame)

    def test_count_that_exactly_fits_is_accepted(self):
        payload = struct.pack('<I', 2) + struct.pack('<I', 0) * 2
        message = codec.decode_server_response(frame_of(PrivilegedUsers.Response.MESSAGE_ID, payload))

        assert isinstance(message, PrivilegedUsers.Response)
        assert message.users == ['', '']

    def test_nested_array_counts(self):
        # A room list: rooms, then (users per room) arrays: the second count lies
        rooms = struct.pack('<I', 1) + struct.pack('<I', 1) + b'r'
        counts = struct.pack('<I', 1) + struct.pack('<I', 0xFFFFFFFF)
        frame = frame_of(RoomList.Response.MESSAGE_ID, rooms + counts)

        with pytest.raises(ProtocolError):
            codec.decode_server_response(frame)

    def test_huge_count_does_not_allocate(self):
        frame = frame_of(
            RoomTickers.Response.MESSAGE_ID, struct.pack('<I', 1) + b'r' * 0 + struct.pack('<I', 0xFFFFFFFF)
        )

        assert peak_memory(lambda: codec.decode_server_response(frame)) < 64 * 1024

    def test_counts_in_a_compressed_listing(self):
        # PeerSharesReply: directory count lies, inside the compressed payload
        payload = zlib.compress(struct.pack('<I', 0x7FFFFFFF))
        frame = frame_of(PeerSharesReply.Request.MESSAGE_ID, payload)

        with pytest.raises(ElementCountError):
            codec.decode_peer(frame)

    def test_attribute_count_inside_a_file_lies(self):
        file_bytes = b'\x01' + struct.pack('<I', 1) + b'f' + struct.pack('<Q', 5) + struct.pack('<I', 0)
        file_bytes += struct.pack('<I', 0xFFFFFFFF)  # attributes
        directory = struct.pack('<I', 1) + b'd' + struct.pack('<I', 1) + file_bytes
        payload = zlib.compress(struct.pack('<I', 1) + directory)

        with pytest.raises(ElementCountError):
            codec.decode_peer(frame_of(PeerSharesReply.Request.MESSAGE_ID, payload))

    def test_directory_and_file_data_minimum_sizes(self):
        assert FileData.min_size() == 1 + 4 + 8 + 4 + 4
        assert DirectoryData.min_size() == 4 + 4


class TestZipBombs:
    def test_output_limit_stops_the_inflate(self):
        bomb = zlib.compress(bytes(32 * MIB))
        assert len(bomb) < 64 * 1024  # a ratio of about 1,000 to 1

        def attempt() -> None:
            decompress_limited(bomb, 1 * MIB)

        with pytest.raises(DecompressedTooLargeError):
            attempt()

        # Memory follows the limit, not the 32 MiB the payload would inflate to
        assert peak_memory(attempt) < 4 * MIB

    def test_bomb_in_a_peer_message_closes_only_through_the_error(self):
        bomb = zlib.compress(bytes(32 * MIB))
        frame = frame_of(PeerSharesReply.Request.MESSAGE_ID, bomb)
        limits = ProtocolLimits(max_decompressed=1 * MIB)

        with pytest.raises(DecompressedTooLargeError) as info:
            codec.decode_peer(frame, limits)

        assert isinstance(info.value, LimitExceededError)
        assert info.value.limit == 1 * MIB

    def test_output_exactly_at_the_limit_is_accepted(self):
        assert decompress_limited(zlib.compress(bytes(1000)), 1000) == bytes(1000)

        with pytest.raises(DecompressedTooLargeError):
            decompress_limited(zlib.compress(bytes(1001)), 1000)

    def test_stream_that_is_cut_short(self):
        compressed = zlib.compress(b'hello world' * 100)

        with pytest.raises(MalformedMessageError):
            decompress_limited(compressed[:-6])

    def test_garbage_is_not_a_zlib_stream(self):
        with pytest.raises(MalformedMessageError):
            decompress_limited(b'this is not compressed at all')

    def test_limit_of_zero_does_not_mean_unlimited(self):
        with pytest.raises(ValueError):
            decompress_limited(zlib.compress(b'x'), 0)

    def test_default_limit_fits_a_very_large_listing(self):
        """The limit is the one of version 1, a list of 1.4M files is 124 MiB"""
        limits = ProtocolLimits()
        assert limits.max_decompressed == 1024 * MIB


class TestStrings:
    def test_string_longer_than_the_message(self):
        frame = frame_of(GetUserStatus.Request.MESSAGE_ID, struct.pack('<I', 0xFFFFFFFF) + b'abc')

        with pytest.raises(MalformedMessageError):
            codec.decode_server_request(frame)

    def test_bytes_that_are_not_valid_utf8_fall_back_to_cp1252(self):
        # 0xE9 alone is not UTF-8, but is é in cp1252
        frame = frame_of(GetUserStatus.Request.MESSAGE_ID, struct.pack('<I', 5) + b'caf\xe9!')

        message = codec.decode_server_request(frame)

        assert isinstance(message, GetUserStatus.Request)
        assert message.username == 'café!'

    def test_bytes_that_are_valid_in_neither_encoding(self):
        # 0x81 is undefined in cp1252
        frame = frame_of(GetUserStatus.Request.MESSAGE_ID, struct.pack('<I', 2) + b'\xff\x81')

        message = codec.decode_server_request(frame)

        assert isinstance(message, GetUserStatus.Request)
        assert message.username == '\xff\x81'

    def test_invalid_utf8_inside_a_compressed_listing(self):
        directory = struct.pack('<I', 1) + b'\x81' + struct.pack('<I', 0)
        payload = zlib.compress(struct.pack('<I', 1) + directory)

        message = codec.decode_peer(frame_of(PeerSharesReply.Request.MESSAGE_ID, payload))

        assert isinstance(message, PeerSharesReply.Request)
        assert [directory.name for directory in message.directories] == ['\x81']


class TestOtherDamage:
    def test_message_code_that_does_not_match_the_class(self):
        frame = build(GetUserStatus.Request).serialize()

        with pytest.raises(MalformedMessageError):
            RoomList.Request.deserialize(0, frame)

    def test_boolean_and_integers_at_their_limits_decode(self):
        frame = frame_of(
            GetUserStatus.Response.MESSAGE_ID, struct.pack('<I', 1) + b'a' + struct.pack('<IB', 0xFFFFFFFF, 1)
        )

        message = codec.decode_server_response(frame)

        assert isinstance(message, GetUserStatus.Response)
        assert message.status == 0xFFFFFFFF

    def test_empty_frame_and_header_only(self):
        for frame in (b'', b'\x00\x00\x00\x00', uint32(0).serialize() + b'\x01'):
            with pytest.raises(ProtocolError):
                codec.decode_server_response(frame)
