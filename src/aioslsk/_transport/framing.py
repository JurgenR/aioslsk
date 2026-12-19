"""Reading frames from a stream

Splitting a stream into frames is I/O, so it lives here and not in
:mod:`aioslsk.protocol`. The layout of a frame and the limits on its length
are defined there (:mod:`aioslsk.protocol.codec`)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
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
from .constants import FRAME_READ_CHUNK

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
    admit: Callable[[int], Awaitable[None]] | None = None,
    progress: Callable[[], None] | None = None,
) -> bytes | None:
    """Read a single frame

    The length in the header is checked against the limit of the channel
    before the body is read

    :param admit: awaited with the length of the frame after the header was
        read and before the body is. It is where a reader waits for memory
    :param progress: called after every piece of a large body that arrived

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

    if admit is not None:
        await admit(length)

    body = await _read_body(reader, length, progress)
    return deobfuscate_frame(header + body) if obfuscated else header + body


async def _read_body(reader: FrameReader, length: int, progress: Callable[[], None] | None) -> bytes:
    if progress is None or length <= FRAME_READ_CHUNK:
        try:
            return await reader.readexactly(length)
        except asyncio.IncompleteReadError as exc:
            raise IncompleteFrameError(length, len(exc.partial)) from exc

    body = bytearray()
    while len(body) < length:
        try:
            body += await reader.readexactly(min(FRAME_READ_CHUNK, length - len(body)))
        except asyncio.IncompleteReadError as exc:
            raise IncompleteFrameError(length, len(body) + len(exc.partial)) from exc
        progress()

    return bytes(body)
