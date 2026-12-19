"""Errors raised by the protocol package

The protocol package depends on nothing else in aioslsk, so these errors do
not derive from the library's error tree. The transport layer wraps them

Every way a peer or the server can send us bytes that do not decode ends in a
:class:`ProtocolError`: the decoder never lets ``struct.error``,
``UnicodeDecodeError``, ``zlib.error``, ``IndexError`` or ``MemoryError``
escape
"""

from __future__ import annotations


class ProtocolError(Exception):
    """Base class for everything that goes wrong in framing or decoding"""


class MalformedMessageError(ProtocolError):
    """The bytes do not form a valid message

    Truncated, a wrong length prefix, a string or array that does not fit or
    an invalid value
    """


class UnknownMessageError(ProtocolError):
    """The message code is not known for the channel it arrived on"""

    def __init__(self, message_id: int, channel: str, data: bytes = b'') -> None:
        super().__init__(f"unknown {channel} message : code {message_id}")
        self.message_id: int = message_id
        self.channel: str = channel
        self.data: bytes = data


class ElementCountError(MalformedMessageError):
    """An array announces more elements than the bytes left can hold"""

    def __init__(self, count: int, minimum_size: int, available: int) -> None:
        super().__init__(
            f"array announces {count} elements of at least {minimum_size} bytes, but only {available} bytes are left"
        )
        self.count: int = count
        self.minimum_size: int = minimum_size
        self.available: int = available


class LimitExceededError(ProtocolError):
    """A resource limit fired

    The connection that sent the data should be closed
    """


class FrameTooLargeError(LimitExceededError):
    """The frame header announces a length over the limit of its channel"""

    def __init__(self, length: int, limit: int, channel: str) -> None:
        super().__init__(f"{channel} frame of {length} bytes exceeds the limit of {limit} bytes")
        self.length: int = length
        self.limit: int = limit
        self.channel: str = channel


class DecompressedTooLargeError(LimitExceededError):
    """The payload inflates to more than the allowed number of bytes"""

    def __init__(self, limit: int) -> None:
        super().__init__(f"payload inflates to more than {limit} bytes")
        self.limit: int = limit


class IncompleteFrameError(ProtocolError):
    """The stream ended in the middle of a frame"""

    def __init__(self, expected: int, received: int) -> None:
        super().__init__(f"connection ended inside a frame : expected {expected} bytes, got {received}")
        self.expected: int = expected
        self.received: int = received
