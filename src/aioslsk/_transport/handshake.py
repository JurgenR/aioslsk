"""The first message of a peer connection: ``PeerInit`` or ``PierceFirewall``

It is read and written before there is a connection object, because what the
connection will be (a message connection or a file connection) depends on it
"""

from __future__ import annotations

import asyncio

from ..protocol import codec, obfuscation
from ..protocol.codec import Channel, ProtocolLimits
from ..protocol.errors import ProtocolError
from ..protocol.messages import PeerInit, PeerPierceFirewall
from ..protocol.primitives import MessageDataclass
from .framing import read_frame

__all__ = [
    'InitMessage',
    'read_init',
    'write_init',
]

InitMessage = PeerInit.Request | PeerPierceFirewall.Request


async def read_init(
    reader: asyncio.StreamReader,
    *,
    obfuscated: bool,
    limits: ProtocolLimits = codec.DEFAULT_LIMITS,
) -> InitMessage | None:
    """Read the first message of a connection

    :return: the message, ``None`` if the peer closed the connection without
        sending anything
    :raise ProtocolError: the data is not a valid message, or is not an
        init message
    :raise OSError: the connection failed
    """
    frame = await read_frame(reader, Channel.PEER_INIT, obfuscated=obfuscated, limits=limits)
    if frame is None:
        return None

    message = codec.decode_peer_init(frame, limits)
    if not isinstance(message, (PeerInit.Request, PeerPierceFirewall.Request)):
        raise ProtocolError(f"expected an init message, got {type(message).__name__}")

    return message


async def write_init(writer: asyncio.StreamWriter, message: MessageDataclass, *, obfuscated: bool) -> None:
    """Send an init message and wait until it has left the buffer"""
    data = message.serialize()
    writer.write(obfuscation.encode(data) if obfuscated else data)
    await writer.drain()
