"""Frame layout, the per channel limits and the decode functions"""

import struct
import zlib

import pytest

from aioslsk.protocol import codec, obfuscation
from aioslsk.protocol.codec import DEFAULT_LIMITS, Channel, ProtocolLimits
from aioslsk.protocol.errors import (
    FrameTooLargeError,
    MalformedMessageError,
    ProtocolError,
    UnknownMessageError,
)
from aioslsk.protocol.messages import Login, PeerInit, PeerUserInfoRequest, Ping
from aioslsk.protocol.primitives import decompress_limited


class TestDefaultLimits:
    def test_default_values(self):
        assert DEFAULT_LIMITS.server_frame == 8 * 1024 * 1024
        assert DEFAULT_LIMITS.distributed_frame == 1024 * 1024
        assert DEFAULT_LIMITS.peer_frame == 512 * 1024 * 1024
        assert DEFAULT_LIMITS.max_decompressed == 512 * 1024 * 1024

    @pytest.mark.parametrize('channel', list(Channel))
    def test_every_channel_has_a_limit(self, channel: Channel):
        assert DEFAULT_LIMITS.frame_limit(channel) > 0


class TestCheckFrameLength:
    @pytest.mark.parametrize('channel', list(Channel))
    def test_length_equal_to_the_limit_is_accepted(self, channel: Channel):
        limit = DEFAULT_LIMITS.frame_limit(channel)

        codec.check_frame_length(limit, channel)

    @pytest.mark.parametrize('channel', list(Channel))
    def test_length_over_the_limit_is_refused(self, channel: Channel):
        limit = DEFAULT_LIMITS.frame_limit(channel)

        with pytest.raises(FrameTooLargeError) as info:
            codec.check_frame_length(limit + 1, channel)

        assert info.value.length == limit + 1
        assert info.value.limit == limit

    @pytest.mark.parametrize('channel', list(Channel))
    def test_custom_limits_are_used(self, channel: Channel):
        limits = ProtocolLimits(server_frame=7, distributed_frame=7, peer_frame=7, peer_init_frame=7)

        codec.check_frame_length(7, channel, limits)
        with pytest.raises(FrameTooLargeError):
            codec.check_frame_length(8, channel, limits)

    @pytest.mark.parametrize('channel', list(Channel))
    def test_the_smallest_announcement_is_accepted(self, channel: Channel):
        codec.check_frame_length(0, channel)


class TestFrameLength:
    def test_frame_length_of_a_header(self):
        assert codec.frame_length(struct.pack('<I', 77)) == 77
        assert codec.frame_length(obfuscation.encode(struct.pack('<I', 77)), obfuscated=True) == 77

    @pytest.mark.parametrize('obfuscated', [False, True])
    def test_frame_length_needs_a_whole_header(self, obfuscated: bool):
        with pytest.raises(MalformedMessageError):
            codec.frame_length(b'\x00\x00', obfuscated=obfuscated)


class TestDecode:
    def test_each_channel_has_its_own_table(self):
        assert isinstance(codec.decode_server_request(Ping.Request().serialize()), Ping.Request)
        assert isinstance(codec.decode_peer(PeerUserInfoRequest.Request().serialize()), PeerUserInfoRequest.Request)
        assert isinstance(codec.decode_peer_init(PeerInit.Request('a', 'P', 0).serialize()), PeerInit.Request)

    def test_server_requests_and_responses_are_different_tables(self):
        login_response = Login.Response(success=False, reason='INVALIDPASS').serialize()

        assert isinstance(codec.decode_server_response(login_response), Login.Response)
        with pytest.raises(ProtocolError):
            # The same code means something else (or nothing) in the other direction
            codec.decode_server_request(login_response)

    @pytest.mark.parametrize(
        'channel, frame',
        [
            (Channel.SERVER, struct.pack('<II', 4, 9999)),
            (Channel.PEER, struct.pack('<II', 4, 9999)),
            (Channel.PEER_INIT, struct.pack('<IB', 1, 200)),
            (Channel.DISTRIBUTED, struct.pack('<IB', 1, 200)),
        ],
    )
    def test_unknown_code_is_reported_with_the_code(self, channel: Channel, frame: bytes):
        decoder = {
            Channel.SERVER: codec.decode_server_response,
            Channel.PEER: codec.decode_peer,
            Channel.PEER_INIT: codec.decode_peer_init,
            Channel.DISTRIBUTED: codec.decode_distributed,
        }[channel]

        with pytest.raises(UnknownMessageError) as info:
            decoder(frame)

        assert info.value.message_id in (9999, 200)
        assert info.value.data == frame

    @pytest.mark.parametrize('frame', [b'', b'\x00', b'\x04\x00\x00\x00', b'\x05\x00\x00\x00\x01\x00'])
    def test_frame_too_short_for_a_code_is_malformed(self, frame: bytes):
        with pytest.raises(MalformedMessageError):
            codec.decode_server_response(frame)

    def test_message_class_lookup(self):
        assert codec.message_class(Channel.SERVER, 1, from_server=True) is Login.Response
        assert codec.message_class(Channel.SERVER, 1, from_server=False) is Login.Request
        assert codec.message_class(Channel.SERVER, 99999) is None

    def test_peek_message_id(self):
        assert codec.peek_message_id(Channel.SERVER, Ping.Request().serialize()) == 32
        assert codec.peek_message_id(Channel.PEER_INIT, PeerInit.Request('a', 'P', 0).serialize()) == 1


class TestDecodeEnforcesFrameLimits:
    """The decode functions apply the limit of the channel"""

    def test_server_frame_over_the_limit(self):
        frame = Login.Request('alice', 'secret', 160, 'x' * 32, 1).serialize()

        with pytest.raises(FrameTooLargeError):
            codec.decode_server_request(frame, ProtocolLimits(server_frame=1))

    def test_frame_at_the_limit_is_decoded(self):
        frame = Login.Request('alice', 'secret', 160, 'x' * 32, 1).serialize()

        message = codec.decode_server_request(frame, ProtocolLimits(server_frame=len(frame) - 4))

        assert isinstance(message, Login.Request)

    @pytest.mark.parametrize(
        'decode, field',
        [
            (codec.decode_peer_init, 'peer_init_frame'),
            (codec.decode_peer, 'peer_frame'),
            (codec.decode_distributed, 'distributed_frame'),
        ],
    )
    def test_other_channels(self, decode, field):
        limits = ProtocolLimits(**{field: 1})

        with pytest.raises(FrameTooLargeError):
            decode(struct.pack('<IB', 100, 0) + bytes(99), limits)


def test_decompress_ignores_bytes_after_the_stream():
    assert decompress_limited(zlib.compress(b'abc') + b'trailing') == b'abc'
