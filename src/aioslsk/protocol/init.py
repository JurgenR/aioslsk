"""Messages that start a peer connection (``PierceFirewall`` and ``PeerInit``)

See :mod:`aioslsk.protocol.messages` for the full list of messages.
"""

from dataclasses import dataclass, field

from .base import PeerInitializationMessage
from .primitives import (
    MessageDataclass,
    string,
    uint8,
    uint32,
    uint64,
)


class PeerPierceFirewall(PeerInitializationMessage):
    """Sent after connection was successfully established in response to a
    :ref:`ConnectToPeer` message. The ``ticket`` used here should be the ticket
    from that :ref:`ConnectToPeer` message

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x00)
        ticket: int = field(metadata={'type': uint32})


class _PeerInitTicket(uint32):
    # Hacky type here: sometimes people will send a uint64 instead of uint32 as
    # the ticket for a PeerInit message

    @classmethod
    def deserialize(cls, pos: int, data: bytes) -> tuple[int, int]:
        if len(data) - pos == 4:
            return super().deserialize(pos, data)
        else:
            return uint64.deserialize(pos, data)


class PeerInit(PeerInitializationMessage):
    """Sent after direct connection was successfully established (not as a
    response to a :ref:`ConnectToPeer` received from the server)

    The ``ticket`` is usually 0 and was filled in with ``ticket`` value from
    the :ref:`SendConnectTicket` message by older versions of the client

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x01)
        username: str = field(metadata={'type': string})
        typ: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': _PeerInitTicket})


# Peer messages
