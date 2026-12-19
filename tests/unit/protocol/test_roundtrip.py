"""Round trip of every message, generated from the field metadata"""

import zlib

import pytest

from aioslsk.protocol import codec
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.primitives import MessageDataclass

from .samples import all_message_classes, build, decode, sample_params


def test_all_messages_are_covered():
    """The tables hold the same classes as the message modules define"""
    from aioslsk.protocol import distributed, init, peer, server
    from aioslsk.protocol.base import DistributedMessage, PeerInitializationMessage, PeerMessage, ServerMessage

    expected = 0
    for module, base in (
        (server, ServerMessage),
        (peer, PeerMessage),
        (distributed, DistributedMessage),
        (init, PeerInitializationMessage),
    ):
        for name in dir(module):
            obj = getattr(module, name)
            if isinstance(obj, type) and issubclass(obj, base) and obj is not base:
                expected += sum(1 for attr in ('Request', 'Response') if hasattr(obj, attr))

    assert len(all_message_classes()) == expected
    assert expected > 100


@pytest.mark.parametrize('variant', ['full', 'minimal'])
@pytest.mark.parametrize('channel, from_server, cls', sample_params())
def test_message_survives_a_round_trip(channel: Channel, from_server: bool, cls: type[MessageDataclass], variant: str):
    message = build(cls, variant)

    frame = message.serialize()

    assert decode(channel, from_server, frame) == message
    assert cls.deserialize(0, frame) == message


@pytest.mark.parametrize('channel, from_server, cls', sample_params())
def test_frame_has_the_announced_length_and_the_code(channel: Channel, from_server: bool, cls: type[MessageDataclass]):
    frame = build(cls).serialize()

    assert codec.frame_length(frame[: codec.HEADER_SIZE]) == len(frame) - codec.HEADER_SIZE
    assert codec.peek_message_id(channel, frame) == int(cls.MESSAGE_ID)
    assert codec.message_class(channel, int(cls.MESSAGE_ID), from_server=from_server) is cls


@pytest.mark.parametrize('channel, from_server, cls', [p for p in sample_params() if p.values[2].COMPRESSED])
def test_compressed_message_payload_inflates_to_the_plain_payload(
    channel: Channel, from_server: bool, cls: type[MessageDataclass]
):
    """Compare the decompressed payload

    The compressed bytes differ between zlib and zlib-ng
    """
    message = build(cls)

    compressed = message.serialize()
    plain = message.serialize(compress=False)

    header = codec.HEADER_SIZE + len(cls.MESSAGE_ID.serialize())
    assert zlib.decompress(compressed[header:]) == plain[header:]


def test_the_compressed_messages_are_the_three_that_carry_listings():
    compressed = sorted(cls.__qualname__ for _, _, _, cls in all_message_classes() if cls.COMPRESSED)

    assert compressed == ['PeerDirectoryContentsReply.Request', 'PeerSearchReply.Request', 'PeerSharesReply.Request']
