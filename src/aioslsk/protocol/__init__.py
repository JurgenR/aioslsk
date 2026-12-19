"""The Soulseek protocol: messages, primitives, framing and obfuscation

This package is public and provisional. It depends on nothing else in
aioslsk. Use ``from aioslsk.protocol import messages as m`` for the messages
"""

from .errors import (
    DecompressedTooLargeError,
    ElementCountError,
    FrameTooLargeError,
    IncompleteFrameError,
    LimitExceededError,
    MalformedMessageError,
    ProtocolError,
    UnknownMessageError,
)

__all__ = [
    'DecompressedTooLargeError',
    'ElementCountError',
    'FrameTooLargeError',
    'IncompleteFrameError',
    'LimitExceededError',
    'MalformedMessageError',
    'ProtocolError',
    'UnknownMessageError',
]
