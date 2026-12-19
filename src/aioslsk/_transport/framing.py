"""Reading frames from a stream

Splitting a stream into frames is I/O, so it lives here and not in
:mod:`aioslsk.protocol`. The layout of a frame and the limits on its length
are defined there (:mod:`aioslsk.protocol.codec`)
"""

from __future__ import annotations

import asyncio
from typing import Protocol

from ..protocol.codec import (
    DEFAULT_LIMITS,
    HEADER_SIZE,
    OBFUSCATED_HEADER_SIZE,
    Channel,
    ProtocolLimits,
    check_frame_length,
    deobfuscate_frame,
    frame_length,
)
from ..protocol.errors import IncompleteFrameError

__all__ = [
    'FrameReader',
    'read_frame',
]


class FrameReader(Protocol):
    """The part of ``asyncio.StreamReader`` that framing needs"""

    async def readexactly(self, n: int, /) -> bytes: ...


async def read_frame(
    reader: FrameReader,
    channel: Channel,
    *,
    obfuscated: bool = False,
    limits: ProtocolLimits = DEFAULT_LIMITS,
) -> bytes | None:
    """Read a single frame

    The length in the header is checked against the limit of the channel
    before the body is read

    :return: the complete frame, de-obfuscated, including the length prefix:
        what the ``deserialize`` method of a message takes. ``None`` if the
        stream ended before the first byte of a frame
    :raise FrameTooLargeError: the header announces more than the limit
    :raise IncompleteFrameError: the stream ended inside a frame
    """
    header_size = OBFUSCATED_HEADER_SIZE if obfuscated else HEADER_SIZE
    try:
        header = await reader.readexactly(header_size)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise IncompleteFrameError(header_size, len(exc.partial)) from exc

    length = frame_length(header, obfuscated=obfuscated)
    check_frame_length(length, channel, limits)

    try:
        body = await reader.readexactly(length)
    except asyncio.IncompleteReadError as exc:
        raise IncompleteFrameError(length, len(exc.partial)) from exc

    return deobfuscate_frame(header + body) if obfuscated else header + body
