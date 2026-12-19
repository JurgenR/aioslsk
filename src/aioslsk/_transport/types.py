"""Small types shared by the transport"""

from __future__ import annotations

import enum

from ..protocol.codec import Channel
from dataclasses import dataclass

__all__ = [
    'CloseReason',
    'Endpoint',
    'PeerKind',
]


class CloseReason(enum.Enum):
    """Why a connection was closed"""

    UNKNOWN = 'unknown'
    REQUESTED = 'requested'
    CONNECT_FAILED = 'connect failed'
    EOF = 'end of stream'
    READ_ERROR = 'read error'
    WRITE_ERROR = 'write error'
    TIMEOUT = 'timeout'
    PROTOCOL_ERROR = 'protocol error'
    OVERLOADED = 'overloaded'


class PeerKind(enum.Enum):
    """The type of a connection to a peer, as the init message names it"""

    PEER = 'P'
    DISTRIBUTED = 'D'
    FILE = 'F'

    @property
    def channel(self) -> Channel:
        """The channel the messages of this kind are on, files have none"""
        if self is PeerKind.FILE:
            raise ValueError("file connections do not carry messages")
        return Channel.PEER if self is PeerKind.PEER else Channel.DISTRIBUTED


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Where to connect to a peer"""

    host: str
    port: int
    obfuscated: bool = False
