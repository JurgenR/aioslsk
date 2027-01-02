"""Frame layout and the message id to class tables of each channel

A frame is a ``uint32`` length followed by that many bytes: the message code
(``uint32`` on the server and peer channels, ``uint8`` on the peer init and
distributed channels) and the payload. On an obfuscated connection the frame
is preceded by a 4 byte key and everything after the key is XOR'd with it
(:mod:`aioslsk.protocol.obfuscation`)

Everything here works on bytes that are already in memory, reading them from
a stream is up to the caller. The limits on what a peer can make us allocate
are defined here:

* the length announced in the header (:func:`check_frame_length`), which the
  caller checks before it reads the body
* the inflated size of a compressed payload (:func:`.decompress_limited`)
* the count of every array (:class:`.array`)

All of them raise a :class:`.ProtocolError`. Closing the connection that sent
the data is up to the caller
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import enum
import struct

from . import distributed, init, obfuscation, peer, server
from .base import DistributedMessage, PeerInitializationMessage, PeerMessage, ServerMessage
from .errors import (
    FrameTooLargeError,
    MalformedMessageError,
    UnknownMessageError,
)
from .primitives import DEFAULT_MAX_DECOMPRESSED_SIZE, MessageDataclass, uint8, uint32

__all__ = [
    'DEFAULT_LIMITS',
    'HEADER_SIZE',
    'OBFUSCATED_HEADER_SIZE',
    'Channel',
    'ProtocolLimits',
    'check_frame_length',
    'decode_distributed',
    'decode_peer',
    'decode_peer_init',
    'decode_server_request',
    'decode_server_response',
    'deobfuscate_frame',
    'frame_length',
    'message_class',
    'message_classes',
    'peek_application_code',
    'peek_message_id',
]

# Referenced so that importing the codec always imports the message modules
_MESSAGE_MODULES = (server, peer, distributed, init)

HEADER_SIZE: int = struct.calcsize('<I')
""":var HEADER_SIZE: Size of the length prefix of a frame"""
OBFUSCATED_HEADER_SIZE: int = obfuscation.KEY_SIZE + HEADER_SIZE
""":var OBFUSCATED_HEADER_SIZE: Size of the key and the (obfuscated) length prefix"""
_APPLICATION_MESSAGE_ID: int = int(distributed.DistributedSearchRequest.Request.MESSAGE_ID)
_PACKED_MESSAGE_ID: int = int(distributed.DistributedServerSearchRequest.Request.MESSAGE_ID)


class Channel(enum.Enum):
    """The kinds of connection that carry framed messages"""

    SERVER = 'server'
    PEER_INIT = 'peer initialization'
    PEER = 'peer'
    DISTRIBUTED = 'distributed'


@dataclass(frozen=True, slots=True)
class ProtocolLimits:
    """Limits on what a peer or the server can make us allocate"""

    server_frame: int = 8 * 1024 * 1024
    distributed_frame: int = 16 * 1024
    peer_frame: int = 448 * 1024 * 1024
    peer_init_frame: int = 16 * 1024
    max_decompressed: int = DEFAULT_MAX_DECOMPRESSED_SIZE

    def frame_limit(self, channel: Channel) -> int:
        match channel:
            case Channel.SERVER:
                return self.server_frame
            case Channel.DISTRIBUTED:
                return self.distributed_frame
            case Channel.PEER_INIT:
                return self.peer_init_frame
            case Channel.PEER:
                return self.peer_frame


DEFAULT_LIMITS = ProtocolLimits()


def frame_length(header: bytes, *, obfuscated: bool = False) -> int:
    """Extract the length announced by a frame header

    :param header: :const:`HEADER_SIZE` bytes, or
        :const:`OBFUSCATED_HEADER_SIZE` bytes if ``obfuscated``
    :return: the number of bytes that follow the header
    """
    if obfuscated:
        if len(header) != OBFUSCATED_HEADER_SIZE:
            raise MalformedMessageError(f"obfuscated frame header must be {OBFUSCATED_HEADER_SIZE} bytes")
        header = obfuscation.decode(header)

    elif len(header) != HEADER_SIZE:
        raise MalformedMessageError(f"frame header must be {HEADER_SIZE} bytes")

    return int(uint32.deserialize(0, header)[1])


def check_frame_length(
    length: int,
    channel: Channel,
    limits: ProtocolLimits = DEFAULT_LIMITS,
) -> None:
    """Check the length announced by a frame header against the channel limit

    This has to happen before the body is read: the length is what the peer
    says, not what it has sent

    :param length: the value returned by :func:`frame_length`
    :raise FrameTooLargeError: the length is more than the limit
    """
    limit = limits.frame_limit(channel)
    if length > limit:
        raise FrameTooLargeError(length, limit, channel.value)


def deobfuscate_frame(data: bytes) -> bytes:
    """Remove the obfuscation of a complete frame"""
    return obfuscation.decode(data)


class _Table:
    """Message code to message class for one direction of one channel"""

    def __init__(self, channel: Channel, base: type, attr: str, id_type: type[uint8] | type[uint32]) -> None:
        self.channel: Channel = channel
        self.id_type: type[uint8] | type[uint32] = id_type
        self.id_size: int = id_type.MIN_SIZE
        self.classes: dict[int, type[MessageDataclass]] = {}

        for msg_class in base.__subclasses__():
            cls = getattr(msg_class, attr, None)
            if cls is None:
                continue

            message_id = int(cls.MESSAGE_ID)
            if message_id in self.classes:
                raise RuntimeError(f"duplicate {channel.value} message id {message_id} : {cls!r}")
            # Not an isinstance check: DistributedServerSearchRequest is a
            # server message that gets passed on as is, its uint32 code fits
            # in the single byte that the channel reads
            if message_id >= 1 << (8 * self.id_size):
                raise RuntimeError(f"{cls!r} : message id {message_id} does not fit in {self.id_size} bytes")
            self.classes[message_id] = cls

    def peek_id(self, frame: bytes) -> int:
        if len(frame) < HEADER_SIZE + self.id_size:
            raise MalformedMessageError(
                f"{self.channel.value} frame of {len(frame)} bytes is too short for a message id"
            )

        return int(self.id_type.deserialize(HEADER_SIZE, frame)[1])

    def decode(self, frame: bytes, limits: ProtocolLimits) -> MessageDataclass:
        # For frames that did not go through the check of the reader
        check_frame_length(len(frame) - HEADER_SIZE, self.channel, limits)

        message_id = self.peek_id(frame)
        try:
            cls = self.classes[message_id]
        except KeyError:
            raise UnknownMessageError(message_id, self.channel.value, frame) from None

        return cls.deserialize(0, frame, max_decompressed=limits.max_decompressed)


_SERVER_REQUESTS = _Table(Channel.SERVER, ServerMessage, 'Request', uint32)
_SERVER_RESPONSES = _Table(Channel.SERVER, ServerMessage, 'Response', uint32)
_PEER_INIT = _Table(Channel.PEER_INIT, PeerInitializationMessage, 'Request', uint8)
_PEER = _Table(Channel.PEER, PeerMessage, 'Request', uint32)
_DISTRIBUTED = _Table(Channel.DISTRIBUTED, DistributedMessage, 'Request', uint8)

_TABLES: dict[Channel, _Table] = {
    Channel.PEER_INIT: _PEER_INIT,
    Channel.PEER: _PEER,
    Channel.DISTRIBUTED: _DISTRIBUTED,
}


def decode_server_response(frame: bytes, limits: ProtocolLimits = DEFAULT_LIMITS) -> MessageDataclass:
    """Decode a message that was sent by the server (client side)"""
    return _SERVER_RESPONSES.decode(frame, limits)


def decode_server_request(frame: bytes, limits: ProtocolLimits = DEFAULT_LIMITS) -> MessageDataclass:
    """Decode a message that was sent to the server (server side)"""
    return _SERVER_REQUESTS.decode(frame, limits)


def decode_peer_init(frame: bytes, limits: ProtocolLimits = DEFAULT_LIMITS) -> MessageDataclass:
    return _PEER_INIT.decode(frame, limits)


def decode_peer(frame: bytes, limits: ProtocolLimits = DEFAULT_LIMITS) -> MessageDataclass:
    return _PEER.decode(frame, limits)


def decode_distributed(frame: bytes, limits: ProtocolLimits = DEFAULT_LIMITS) -> MessageDataclass:
    """Decode a message of a distributed connection

    The code of a :class:`.DistributedSearchRequest` is not enough to know what
    it contains. Without the application code of a search request it is decoded
    as a :class:`.DistributedApplicationMessage`, also when it is packed in a
    message of the server
    """
    check_frame_length(len(frame) - HEADER_SIZE, Channel.DISTRIBUTED, limits)

    contents = frame
    message_id = _DISTRIBUTED.peek_id(frame)
    if message_id == _PACKED_MESSAGE_ID:
        contents = server.EmbeddedDistributedMessage.Response.deserialize(0, frame).to_distributed_message()
        message_id = _DISTRIBUTED.peek_id(contents)
        if message_id != _APPLICATION_MESSAGE_ID:
            raise UnknownMessageError(message_id, 'embedded distributed', frame)

    if message_id == _APPLICATION_MESSAGE_ID and peek_application_code(contents) != distributed.SEARCH_APPLICATION_CODE:
        return distributed.DistributedApplicationMessage.Request.deserialize(0, contents)

    return _DISTRIBUTED.decode(frame, limits)


def peek_application_code(frame: bytes) -> int:
    """Read what a distributed message contains without decoding it

    :param frame: message with the code of a :class:`.DistributedSearchRequest`
    """
    pos = HEADER_SIZE + uint8.MIN_SIZE
    if len(frame) < pos + uint32.MIN_SIZE:
        raise MalformedMessageError(f"distributed frame of {len(frame)} bytes is too short for an application code")

    return int(uint32.deserialize(pos, frame)[1])


def peek_message_id(channel: Channel, frame: bytes, *, from_server: bool = True) -> int:
    """Read the message code without decoding the message

    :param from_server: for the server channel, whether the frame was sent by
        the server (default) or to it. Both use the same layout
    """
    table = _SERVER_RESPONSES if channel is Channel.SERVER else _TABLES[channel]
    return table.peek_id(frame)


def message_class(
    channel: Channel,
    message_id: int,
    *,
    from_server: bool = True,
) -> type[MessageDataclass] | None:
    """Look up the class of a message code, ``None`` if it is not known

    This is how the transport finds out whether a message is compressed
    (:attr:`.MessageDataclass.COMPRESSED`) before deciding where to decode it

    :param from_server: for the server channel, look in the messages sent by
        the server (default) or the ones sent to it
    """
    if channel is Channel.SERVER:
        table = _SERVER_RESPONSES if from_server else _SERVER_REQUESTS
    else:
        table = _TABLES[channel]
    return table.classes.get(message_id)


def message_classes(channel: Channel, *, from_server: bool = True) -> Mapping[int, type[MessageDataclass]]:
    """All the messages of a channel by message code"""
    if channel is Channel.SERVER:
        table = _SERVER_RESPONSES if from_server else _SERVER_REQUESTS
    else:
        table = _TABLES[channel]
    return dict(table.classes)
