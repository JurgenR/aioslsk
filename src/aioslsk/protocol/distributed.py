"""Messages exchanged between peers over a distributed (``D``) connection

See :mod:`aioslsk.protocol.messages` for the full list of messages.
"""

from dataclasses import dataclass, field

from .base import DistributedMessage
from .primitives import (
    MessageDataclass,
    string,
    uint8,
    uint32,
)


class DistributedPing(DistributedMessage):
    """Ping request from the parent. Most clients do not send this.

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x00)


class DistributedInit(DistributedMessage):
    """Deprecated distributed network related message

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x01)
        unknown1: int = field(metadata={'type': uint32})
        unknown2: int = field(metadata={'type': uint32})
        unknown3: str = field(metadata={'type': uint8})
        port: int = field(metadata={'type': uint32})


class DistributedSearchRequest(DistributedMessage):
    """Search request coming from the parent

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x03)
        # Should always be 0x31
        unknown: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class DistributedBranchLevel(DistributedMessage):
    """Distributed branch level

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x04)
        level: int = field(metadata={'type': uint32})


class DistributedBranchRoot(DistributedMessage):
    """Distributed branch root

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x05)
        username: str = field(metadata={'type': string})


class DistributedChildDepth(DistributedMessage):
    """Used by SoulSeek NS and still passed on by SoulSeekQt, sent to the
    parent upon connecting to that parent (although unclear what happens when
    a peer attaches to another parent while already having children). The parent
    should increase the ``depth`` by 1 until it reaches the branch root, which
    should increase by 1 and send it to the server as a :ref:`ChildDepth`
    message.

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x07)
        depth: int = field(metadata={'type': uint32})


class DistributedServerSearchRequest(DistributedMessage):
    """Deprecated message that was used to circumvent a bug in the SoulSeek
    client: the branch root used to pass the ServerSearchRequest as-is to
    all its children instead of unpacking it first; meaning we used to get this
    message if we were at level 1. If we get this message we should translate it
    to a proper DistributedSearchRequest message.

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x5D)
        distributed_code: int = field(metadata={'type': uint8})
        unknown: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})
