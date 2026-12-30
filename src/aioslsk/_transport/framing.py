"""Reading frames from a stream

Splitting a stream into frames is I/O, so it lives here and not in
:mod:`aioslsk.protocol`. The layout of a frame and the limits on its length
are defined there (:mod:`aioslsk.protocol.codec`)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from ..protocol import obfuscation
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
from ..protocol.primitives import uint32
from .constants import FRAME_PROGRESS_SIZE, FRAME_READ_CHUNK

__all__ = [
    'BodyReader',
    'FrameReader',
    'MessageHeader',
    'read_body',
    'read_frame',
    'read_header',
    'read_message_id',
]

MESSAGE_ID_SIZE: int = uint32.MIN_SIZE


class FrameReader(Protocol):
    """The part of ``asyncio.StreamReader`` that framing needs"""

    async def readexactly(self, n: int, /) -> bytes: ...


class PieceReader(Protocol):
    """The part of ``asyncio.StreamReader`` that reading in pieces needs"""

    async def read(self, n: int, /) -> bytes: ...


@dataclass(slots=True)
class MessageHeader:
    """The start of a frame that is being read

    :param data: what was read, as it came
    :param length: what the frame says that follows the length prefix
    """

    data: bytes
    length: int
    obfuscated: bool

    @property
    def missing(self) -> int:
        """Bytes of the frame that are still to be read"""
        prefix = OBFUSCATED_HEADER_SIZE if self.obfuscated else HEADER_SIZE
        return self.length + prefix - len(self.data)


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
    header = await read_header(reader, channel, obfuscated=obfuscated, limits=limits)
    if header is None:
        return None

    if admit is not None:
        await admit(header.length)

    return await read_body(reader, header, progress=progress)


async def read_header(
    reader: FrameReader,
    channel: Channel,
    *,
    obfuscated: bool = False,
    limits: ProtocolLimits = DEFAULT_LIMITS,
) -> MessageHeader | None:
    """Read the start of a frame, see :func:`read_frame`"""
    header_size = OBFUSCATED_HEADER_SIZE if obfuscated else HEADER_SIZE
    try:
        header = await reader.readexactly(header_size)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise IncompleteFrameError(header_size, len(exc.partial)) from exc

    length = frame_length(header, obfuscated=obfuscated)
    check_frame_length(length, channel, limits)

    return MessageHeader(header, length, obfuscated)


async def read_message_id(reader: FrameReader, header: MessageHeader) -> int | None:
    """Read the message code of a peer message, it is added to the header

    :return: ``None`` when the frame is too short to have one
    """
    if header.length < MESSAGE_ID_SIZE:
        return None

    header.data += await _read_exactly(reader, MESSAGE_ID_SIZE)
    data = deobfuscate_frame(header.data) if header.obfuscated else header.data
    return int(uint32.deserialize(HEADER_SIZE, data)[1])


async def read_body(reader: FrameReader, header: MessageHeader, *, progress: Callable[[], None] | None = None) -> bytes:
    """Read the rest of a frame

    :return: the complete frame, see :func:`read_frame`
    """
    data = header.data + await _read_body(reader, header.missing, progress)
    return deobfuscate_frame(data) if header.obfuscated else data


class BodyReader:
    """Reads the rest of a frame as it comes in, de-obfuscated"""

    def __init__(self, reader: PieceReader, header: MessageHeader) -> None:
        self._reader: PieceReader = reader
        self._expected: int = header.missing
        self._missing: int = header.missing
        self._decoder: obfuscation.PieceDecoder | None = (
            obfuscation.PieceDecoder(header.data) if header.obfuscated else None
        )

    async def read(self) -> bytes:
        """The next piece, empty at the end of the frame

        :raise IncompleteFrameError: the stream ended inside the frame
        """
        if not self._missing:
            return b''

        data = await self._reader.read(min(FRAME_READ_CHUNK, self._missing))
        if not data:
            raise IncompleteFrameError(self._expected, self._expected - self._missing)

        self._missing -= len(data)
        return data if self._decoder is None else self._decoder.decode(data)


async def _read_exactly(reader: FrameReader, length: int) -> bytes:
    try:
        return await reader.readexactly(length)

    except asyncio.IncompleteReadError as exc:
        raise IncompleteFrameError(length, len(exc.partial)) from exc


async def _read_body(reader: FrameReader, length: int, progress: Callable[[], None] | None) -> bytes:
    if progress is None or length <= FRAME_PROGRESS_SIZE:
        try:
            return await reader.readexactly(length)
        except asyncio.IncompleteReadError as exc:
            raise IncompleteFrameError(length, len(exc.partial)) from exc

    body = bytearray()
    while len(body) < length:
        try:
            body += await reader.readexactly(min(FRAME_PROGRESS_SIZE, length - len(body)))
        except asyncio.IncompleteReadError as exc:
            raise IncompleteFrameError(length, len(body) + len(exc.partial)) from exc
        progress()

    return bytes(body)
