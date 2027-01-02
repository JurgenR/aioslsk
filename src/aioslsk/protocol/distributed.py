"""Messages exchanged between peers over a distributed (``D``) connection

See :mod:`aioslsk.protocol.messages` for the full list of messages.
"""

from dataclasses import dataclass, field

from .base import DistributedMessage
from .primitives import (
    DistributedPathEntry,
    MessageDataclass,
    array,
    boolean,
    ipaddr,
    rawbytes,
    string,
    uint32,
    uint8,
)

SEARCH_APPLICATION_CODE: int = 0x31
"""Application code of a distributed message that contains a search request"""


class DistributedPing(DistributedMessage):
    """Ping request from the parent. Most clients do not send this

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x00)


class DistributedBroadcast(DistributedMessage):
    """Broadcasts a message through the distributed network, only used by client
    versions 136 to 139. The message is passed on to the parent and children,
    except to the user it was received from

    * ``path`` : Users that passed on the message. The user we received the
      message from is not included
    * ``code`` : Type of the message in ``payload``. Known values are 0 (empty
      payload), 8 (search), 47 (exact file search) and 49 (search)
    * ``accept_children`` : Whether the sender has room for more children
    * ``port`` : Port on which the sender accepts distributed connections

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x01)
        path: list[DistributedPathEntry] = field(metadata={'type': array, 'subtype': DistributedPathEntry})
        code: int = field(metadata={'type': uint32})
        accept_children: bool = field(metadata={'type': boolean})
        port: int = field(metadata={'type': uint32})
        payload: bytes = field(default=b'', metadata={'type': rawbytes})


class DistributedDirectMessage(DistributedMessage):
    """Sends a message to a specific user through the distributed network, only
    used by client versions 136 to 139. The parameters are the same as for
    :ref:`DistributedBroadcast` except for ``destination_ip``. This is the user
    that should receive the message or 0.0.0.0 if it arrived

    The only known ``code`` is 9, ``payload`` then contains a compressed search
    result similar to :ref:`PeerSearchReply`

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x02)
        path: list[DistributedPathEntry] = field(metadata={'type': array, 'subtype': DistributedPathEntry})
        code: int = field(metadata={'type': uint32})
        accept_children: bool = field(metadata={'type': boolean})
        port: int = field(metadata={'type': uint32})
        destination_ip: str = field(metadata={'type': ipaddr})
        payload: bytes = field(metadata={'type': rawbytes})


class DistributedSearchRequest(DistributedMessage):
    """Search request that is distributed through the network, received from the
    parent. This is the :ref:`DistributedApplicationMessage` with application
    code 49

    * ``code`` : Application code, 49 (0x31) identifies a search request.
      Currently this is the only value that is known to be supported
    * ``username`` : Username of the user performing the search
    * ``ticket`` : Search ticket
    * ``query`` : Search query

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x03)
        code: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class DistributedApplicationMessage:
    """Distributes an application message through the distributed network. The
    application code is not the same as the message code: it tells how the
    ``payload`` should be interpreted

    * ``code`` : Application code. The only known value used in this message is
      49 (0x31), this is the :ref:`DistributedSearchRequest`
    * ``payload`` : Contents of the message, depends on the ``code``

    Messages with an unrecognized application code should be passed on without
    interpreting the ``payload``. The library uses this class for those messages

    :status: UNKNOWN
    """

    # Does not inherit from DistributedMessage because the message code is not
    # enough to recognize it, decode_distributed
    # looks at the application code
    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x03)
        code: int = field(metadata={'type': uint32})
        payload: bytes = field(default=b'', metadata={'type': rawbytes})


class DistributedBranchLevel(DistributedMessage):
    """Sent to a child to let it know our level in the distributed network. The
    branch root has ``level`` 0, the level of the child is the received
    ``level`` increased by 1

    Sent when a child connects to us and when our level changes. The
    :ref:`BranchLevel` message is used to notify the server

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x04)
        level: int = field(metadata={'type': uint32})


class DistributedBranchRoot(DistributedMessage):
    """Sent to a child to let it know the username of the branch root. The child
    passes on this ``username`` to its own children as-is

    Sent when a child connects to us and when our branch root changes, also when
    we are the branch root ourselves. Some clients omit the message if their
    level is 0. The :ref:`BranchRoot` message is used to notify the server

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x05)
        username: str = field(metadata={'type': string})


class DistributedDeliveryReport(DistributedMessage):
    """Passed on to our children after receiving a :ref:`DeliveryReport` or
    this message from our parent

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x06)
        report_id: int = field(metadata={'type': uint32})


class DistributedChildDepth(DistributedMessage):
    """Notify the parent of the depth of the distributed tree below us. A peer
    without children has a ``depth`` of 0

    The parent should keep track of the ``depth`` of each of its children. The
    highest ``depth`` increased by 1 is the depth of the parent, which it sends
    to its own parent. The branch root sends it to the server using the
    :ref:`ChildDepth` message

    SoulSeek NS sends this message when connecting to a parent and when the
    ``depth`` changes. SoulSeekQt handles the message but was not found to send
    it, it only sends :ref:`ChildDepth` to the server

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint8(0x07)
        depth: int = field(metadata={'type': uint32})


class DistributedServerSearchRequest(DistributedMessage):
    """Legacy form of a distributed message that is embedded in a message from
    the server. Due to a bug in older versions of SoulSeekQt the branch root
    passed on the :ref:`EmbeddedDistributedMessage` as-is to its children
    instead of extracting the distributed message. It should be extracted before
    passing it on

    The embedded message is not necessarily a search request, this depends on:

    * ``distributed_code`` : Code of the embedded distributed message
    * ``code`` : If the ``distributed_code`` is 3, the application code
      described in :ref:`DistributedApplicationMessage`

    The parameters below are the ones of a search request (3 and 49). The
    library passes on messages with another application code as a
    :ref:`DistributedApplicationMessage`, embedded messages with another
    ``distributed_code`` are not supported and ignored

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x5D)
        distributed_code: int = field(metadata={'type': uint8})
        code: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})
