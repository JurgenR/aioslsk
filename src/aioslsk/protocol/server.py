"""Messages exchanged between the client and the server

See :mod:`aioslsk.protocol.messages` for the full list of messages.
"""

from dataclasses import dataclass, field

from .base import ServerMessage
from .primitives import (
    DistributedNode,
    MessageDataclass,
    PotentialParent,
    Recommendation,
    RoomInfo,
    RoomTicker,
    SearchCorrelation,
    SimilarUser,
    UserStats,
    array,
    boolean,
    int32,
    ipaddr,
    rawbytes,
    string,
    uint16,
    uint32,
    uint64,
)


class Login(ServerMessage):
    """Login into the server, this should be the first message sent to the
    server upon connecting

    * The ``md5hash`` parameter in the request is the MD5 hash of the
      concatenated ``username`` and ``password``
    * The ``md5hash`` parameter in the response is the MD5 hash of the
      ``password``

    The ``is_supporter`` flag indicates whether the user has ever donated

    aioslsk uses reserved client version 175. Minor version could be modified
    if significant changes are made to network capabilities

    Older client versions (at least 149 or below) would not send the
    ``md5hash`` and ``minor_version``

    More information on versions can found in the
    `Nicotine+ documentation <https://nicotine-plus.org/doc/SLSKPROTOCOL.html>`_

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x01)
        username: str = field(metadata={'type': string})
        password: str = field(repr=False, metadata={'type': string})
        client_version: int = field(metadata={'type': uint32})
        md5hash: str = field(repr=False, metadata={'type': string})
        minor_version: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x01)
        success: bool = field(metadata={'type': boolean})
        greeting: str | None = field(default=None, metadata={'type': string, 'if_true': 'success'})
        ip: str | None = field(default=None, metadata={'type': ipaddr, 'if_true': 'success'})
        md5hash: str | None = field(default=None, repr=False, metadata={'type': string, 'if_true': 'success'})
        is_supporter: bool | None = field(
            default=None, metadata={'type': boolean, 'if_true': 'success', 'optional': True}
        )
        reason: str | None = field(default=None, metadata={'type': string, 'if_false': 'success'})


class SetListenPort(ServerMessage):
    """Advertise our listening ports to the server

    Obfuscated port: this part seems to be optional, either it can be omitted
    completely or both values set to ``0``

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x02)
        port: int = field(metadata={'type': uint32})
        obfuscated_port_amount: int | None = field(default=None, metadata={'type': uint32, 'optional': True})
        obfuscated_port: int | None = field(default=None, metadata={'type': uint32, 'optional': True})


class GetPeerAddress(ServerMessage):
    """Retrieve the IP address/port of a peer. Obfuscated port: this part is
    optional, either it can be omitted completely or both values set to ``0`` to
    indicate there is no obfuscated port

    If the peer does not exist or is not logged on the server will respond with
    IP address set to ``0.0.0.0``, port set to ``0``

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x03)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x03)
        username: str = field(metadata={'type': string})
        ip: str = field(metadata={'type': ipaddr})
        port: int = field(metadata={'type': uint32})
        obfuscated_port_amount: int | None = field(default=None, metadata={'type': uint32, 'optional': True})
        obfuscated_port: int | None = field(default=None, metadata={'type': uint16, 'optional': True})


class AddUser(ServerMessage):
    """When a user is added with this message the server will automatically send
    user status updates using the :ref:`GetUserStatus` message

    When a user sends a message to multiple users using the
    :ref:`PrivateChatMessageUsers` message then this message will only be
    received if the sender was added first using this message

    To remove a user use the :ref:`RemoveUser` message. Keep in mind that you
    will still receive status updates in case you are joined in the same room
    with the user

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x05)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x05)
        username: str = field(metadata={'type': string})
        exists: bool = field(metadata={'type': boolean})
        status: int | None = field(default=None, metadata={'type': uint32, 'if_true': 'exists'})
        user_stats: UserStats | None = field(default=None, metadata={'type': UserStats, 'if_true': 'exists'})
        country_code: str | None = field(default=None, metadata={'type': string, 'if_true': 'exists', 'optional': True})


class RemoveUser(ServerMessage):
    """Remove the tracking of user status which was previously added with the
    :ref:`AddUser` message

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x06)
        username: str = field(metadata={'type': string})


class GetUserStatus(ServerMessage):
    """Get the user status. The server will automatically send updates for users
    that we have added with :ref:`AddUser` or which we share a room with

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x07)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x07)
        username: str = field(metadata={'type': string})
        status: int = field(metadata={'type': uint32})
        privileged: bool = field(metadata={'type': boolean})


class GetChildRooms(ServerMessage):
    """Get the rooms below another room, used when rooms had a numeric ID and
    could contain other rooms. Use 0 as ``room_id`` for the root

    The response contains the permanent rooms, see
    :ref:`GetTemporaryChildRooms` for the rooms created by users

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x08)
        room_id: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x08)
        room_id: int = field(metadata={'type': uint32})
        rooms: list[RoomInfo] = field(metadata={'type': array, 'subtype': RoomInfo})


class GetTemporaryChildRooms(ServerMessage):
    """Get the rooms created by users below another room, used when rooms had a
    numeric ID. See :ref:`GetChildRooms`

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x09)
        room_id: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x09)
        room_id: int = field(metadata={'type': uint32})
        rooms: list[RoomInfo] = field(metadata={'type': array, 'subtype': RoomInfo})


class CreateRoom(ServerMessage):
    """Create a room below another room, used when rooms had a numeric ID. Use
    0 as ``parent_id`` to create a room that can be joined using
    :ref:`JoinRoomByName`

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0A)
        parent_id: int = field(metadata={'type': uint32})
        name: str = field(metadata={'type': string})
        password: str = field(repr=False, metadata={'type': string})


class IgnoreUser(ServerMessage):
    """Sent when we want to ignore a user. Received when another user ignores us

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0B)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x0B)
        username: str = field(metadata={'type': string})


class UnignoreUser(ServerMessage):
    """Sent when we want to unignore a user. Received when another user
    unignores us

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0C)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x0C)
        username: str = field(metadata={'type': string})


class RoomChatMessage(ServerMessage):
    """Used when sending a message to a room or receiving a message from someone
    (including self) who sent a message to a room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0D)
        room: str = field(metadata={'type': string})
        message: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x0D)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})
        message: str = field(metadata={'type': string})


class JoinRoom(ServerMessage):
    """Used when we want to join a chat room. If the chat room does not exist
    it will be created. Upon successfully joining the room the server will send
    the response message, otherwise :ref:`CannotCreateRoom` can be sent

    The ``is_private`` parameter should be ``1`` to create a private room, it can
    be omitted for public rooms

    The lists of the response describe the users in the room and have the same
    order. The ``owner`` and ``operators`` are only sent for private rooms

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0E)
        room: str = field(metadata={'type': string})
        is_private: int = field(default=0, metadata={'type': uint32, 'optional': True})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x0E)
        room: str = field(metadata={'type': string})
        users: list[str] = field(metadata={'type': array, 'subtype': string})
        users_status: list[int] = field(metadata={'type': array, 'subtype': uint32})
        users_stats: list[UserStats] = field(metadata={'type': array, 'subtype': UserStats})
        users_slots_free: list[int] = field(metadata={'type': array, 'subtype': uint32})
        users_countries: list[str] = field(metadata={'type': array, 'subtype': string})
        owner: str | None = field(default=None, metadata={'type': string, 'optional': True})
        operators: list[str] | None = field(default=None, metadata={'type': array, 'subtype': string, 'optional': True})


class LeaveRoom(ServerMessage):
    """Used when we want to leave a chat room. The receive message is
    confirmation that we left the room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0F)
        room: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x0F)
        room: str = field(metadata={'type': string})


class UserJoinedRoom(ServerMessage):
    """Received when a user joined a room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x10)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})
        status: int = field(metadata={'type': uint32})
        user_stats: UserStats = field(metadata={'type': UserStats})
        slots_free: int = field(metadata={'type': uint32})
        country_code: str = field(metadata={'type': string})


class UserLeftRoom(ServerMessage):
    """Received when a user left a room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x11)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})


class ConnectToPeer(ServerMessage):
    """Used for making an indirect connection to another peer. If an indirect
    connection is needed the request should be sent to the server who will pass
    on the message to the other peer. The peer should try to make a connection
    with the information (IP, port) provided by the server

    Likewise if the response is received an attempt should be made to connect
    to the requesting peer

    Peer A --Request(username=Peer B)--> Server --Response(username=Peer A)--> Peer B

    Also see: :ref:`CannotConnect`

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x12)
        ticket: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})
        typ: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x12)
        username: str = field(metadata={'type': string})
        typ: str = field(metadata={'type': string})
        ip: str = field(metadata={'type': ipaddr})
        port: int = field(metadata={'type': uint32})
        ticket: int = field(metadata={'type': uint32})
        privileged: bool = field(metadata={'type': boolean})
        obfuscated_port_amount: int | None = field(default=None, metadata={'type': uint32, 'optional': True})
        obfuscated_port: int | None = field(default=None, metadata={'type': uint32, 'optional': True})


class PrivateChatMessage(ServerMessage):
    """Send or receive a private message. The ``chat_id`` should be used in the
    :ref:`PrivateChatMessageAck` message to acknowledge the message has been
    received. If the acknowledgement is not sent the server will repeat the
    message on the next logon

    The ``is_direct`` boolean indicates whether it is the first attempt to send
    the message, if the server retries then this parameter will be false

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x16)
        username: str = field(metadata={'type': string})
        message: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x16)
        chat_id: int = field(metadata={'type': uint32})
        timestamp: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})
        message: str = field(metadata={'type': string})
        is_direct: bool | None = field(default=False, metadata={'type': boolean, 'optional': True})

        @property
        def is_admin(self) -> bool | None:
            """Only kept to keep backward compatibility. Use ``is_direct``

            This property does not actually represent whether the message was sent
            by an admin. Instead it represents whether the message was sent directly
            or was queued on the server before being sent (example, when user was
            offline and came back online)
            """
            return self.is_direct

        @is_admin.setter
        def is_admin(self, value: bool):
            self.is_direct = value


class PrivateChatMessageAck(ServerMessage):
    """Acknowledge we have received a private message after receiving a
    :ref:`PrivateChatMessage`

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x17)
        chat_id: int = field(metadata={'type': uint32})


class RegisterAccount(ServerMessage):
    """Create an account, only used by client versions 043 and 061. Newer
    clients create an account by logging in with a username that does not exist

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x18)
        username: str = field(metadata={'type': string})
        password: str = field(repr=False, metadata={'type': string})
        client_version: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x18)
        success: bool = field(metadata={'type': boolean})


class FileSearchRoom(ServerMessage):
    """Deprecated message for searching a room

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x19)
        ticket: int = field(metadata={'type': uint32})
        room_id: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class FileSearch(ServerMessage):
    """Search for files on the entire network. The users who have matching files
    respond with a :ref:`PeerSearchReply` containing the same ``ticket``

    The response is received when another user performed a :ref:`RoomSearch` or
    :ref:`UserSearch` request and we are part of the room or we are the user the
    user would like to search in

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x1A)
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x1A)
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class SetStatus(ServerMessage):
    """Used to update the online status. Possible values for ``status``:
    online = 2, away = 1, offline = 0

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x1C)
        status: int = field(metadata={'type': uint32})


class GetRoomInfo(ServerMessage):
    """Get information on a single room, used when rooms had a numeric ID.
    ``room`` is only present when the room was found

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x1D)
        room_id: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x1D)
        room_id: int = field(metadata={'type': uint32})
        is_found: bool = field(metadata={'type': boolean})
        room: RoomInfo | None = field(default=None, metadata={'type': RoomInfo, 'if_true': 'is_found'})


class JoinRoomByName(ServerMessage):
    """Join a room using its name, used when rooms had a numeric ID

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x1F)
        name: str = field(metadata={'type': string})
        password: str = field(repr=False, metadata={'type': string})


class Ping(ServerMessage):
    """Send a ping to the server to let it know we are still alive (every 5
    minutes)

    Older server versions would respond to this message with the response message

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x20)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x20)


class SendConnectTicket(ServerMessage):
    """Deprecated predecessor to :ref:`ConnectToPeer`. A peer would send this
    message to the server when wanting to create a connection to another peer,
    the server would then pass to this to the targeted peer

    The value of the ``ticket`` parameter would be used in the :ref:`PeerInit`
    message

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x21)
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x21)
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})


class SendDownloadSpeed(ServerMessage):
    """Sent by old clients after download has completed. :ref:`SendUploadSpeed`
    should be used instead. The ``speed`` value should be in bytes per second

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x22)
        username: str = field(metadata={'type': string})
        speed: int = field(metadata={'type': uint32})


class SharedFoldersFiles(ServerMessage):
    """Let the server know the amount of files and directories we are sharing.
    These would be returned in several messages, for example the
    :ref:`GetUserStats` and :ref:`AddUser` messages

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x23)
        shared_folder_count: int = field(metadata={'type': uint32})
        shared_file_count: int = field(metadata={'type': uint32})


class GetUserStats(ServerMessage):
    """Request a user's transfer statistics. This message will be received
    automatically for users with which we share a room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x24)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x24)
        username: str = field(metadata={'type': string})
        user_stats: UserStats = field(metadata={'type': UserStats})


class DeprecatedRoomTicker(ServerMessage):
    """The ticker of a user in a room was changed, used when rooms had a
    numeric ID. The ticker is removed when ``ticker`` is empty. Replaced by
    :ref:`RoomTickerAdded` and :ref:`RoomTickerRemoved`

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x25)
        room_id: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})
        ticker: str = field(metadata={'type': string})


class UploadSlotsFull(ServerMessage):
    """Notify the server whether all upload slots are in use: 1 if they are, 0
    if a slot is available. The response is received for users in the same room

    Client versions 126 and 127 use the opposite values and different
    parameters

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x28)
        slots_full: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x28)
        username: str = field(metadata={'type': string})
        slots_full: int = field(metadata={'type': uint32})


class Kicked(ServerMessage):
    """You were kicked from the server. This message is currently only known to
    be sent when the user was logged into at another location

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x29)


class UserSearch(ServerMessage):
    """Search for a file on a specific user, the user will receive this query
    in the form of a :ref:`FileSearch` message

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x2A)
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class DeprecatedGetItemRecommendations(ServerMessage):
    """Similar to :ref:`GetItemRecommendations` except that no score is returned

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x32)
        item: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x32)
        item: str = field(metadata={'type': string})
        recommendations: list[str] = field(metadata={'type': array, 'subtype': string})


class AddInterest(ServerMessage):
    """Adds an interest. This is used when requesting recommendations
    (eg.: :ref:`GetRecommendations`, ...)

    Old servers sent a response when the interest was added. Clients ignore it
    since version 108

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x33)
        interest: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x33)
        interest: str = field(metadata={'type': string})


class RemoveInterest(ServerMessage):
    """Removes an interest previously added with :ref:`AddInterest` message

    Old servers sent a response when the interest was removed. Clients ignore it
    since version 108

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x34)
        interest: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x34)
        interest: str = field(metadata={'type': string})


class GetRecommendations(ServerMessage):
    """Request the server to send a list of recommendations and
    unrecommendations. A maximum of 100 each will be returned. The score can be
    negative

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x36)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x36)
        recommendations: list[Recommendation] = field(metadata={'type': array, 'subtype': Recommendation})
        unrecommendations: list[Recommendation] = field(metadata={'type': array, 'subtype': Recommendation})


class GetInterests(ServerMessage):
    """Request the server the list of interests it currently has stored for us.
    This was sent by older clients during logon, presumably to sync the
    interests on the client and the server. Deprecated as the client should just
    advertise all interests after logon using the :ref:`AddInterest` and
    :ref:`AddHatedInterest` messages

    Not known whether the server still responds to this command

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x37)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x37)
        interests: list[str] = field(metadata={'type': array, 'subtype': string})


class GetGlobalRecommendations(ServerMessage):
    """Get the global list of recommendations. This does not take into account
    interests or hated interests that were previously added and is just a
    ranking of interests that other users have set

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x38)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x38)
        recommendations: list[Recommendation] = field(metadata={'type': array, 'subtype': Recommendation})
        unrecommendations: list[Recommendation] = field(metadata={'type': array, 'subtype': Recommendation})


class GetUserInterests(ServerMessage):
    """Get the interests and hated interests of a particular user

    Used by SoulSeek NS clients, SoulSeekQt does not have this message

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x39)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x39)
        username: str = field(metadata={'type': string})
        interests: list[str] = field(metadata={'type': array, 'subtype': string})
        hated_interests: list[str] = field(metadata={'type': array, 'subtype': string})


class ExecuteCommand(ServerMessage):
    """Send a command to the server

    The command type has only ever been seen as having value ``admin``, the
    ``arguments`` array's first value is always the subcommand:

    * ``command_type`` : ``admin``
    * ``arguments``

      * 0 : ``silence``
      * 1 : ``some user``

    The following subcommands were known to a private server from February 2002,
    all arguments are strings:

    ================  ==================  ======================================
    Subcommand        Arguments           Description
    ================  ==================  ======================================
    ``debuginfo``                         Report on the consistency of the
                                          connections
    ``stats``                             Get the peak user record
    ``adminlist``                         List the usernames of the
                                          administrators
    ``silencedlist``                      List the usernames of the silenced
                                          users
    ``adduser``       username, password  Create an account if it doesn't exist
    ``removeuser``    username            Remove an existing account
    ``silence``       username            Silence an existing account. Room and
                                          private messages sent by the user are
                                          dropped by the server
    ``unsilence``     username            Remove the silence from an existing
                                          account
    ``setpublic``     on or off           Enable or disable automatic account
                                          registration
    ``addadmin``      username            Make an existing account administrator
    ``removeadmin``   username            Revoke administrator rights, not
                                          possible for the server owner
    ``setuserpass``   username, password  Change the password of an existing
                                          account
    ``socketinfo``    connection index    Get diagnostics on the state of a
                                          connection, the index is a decimal
                                          number
    ``findsocket``    connection index    Find references to a connection in the
                                          collections of the server, the index
                                          is a decimal number
    ================  ==================  ======================================

    Only administrators could execute these commands. That server responded with
    a single string containing a human-readable result, also in case of an error
    (missing arguments, unknown command, insufficient permissions, ...):

    * An unknown command type returned ``Command not recognized.``
    * An unknown subcommand returned ``Admin command not recognized.``, provided
      it had enough arguments
    * There was no response if the request was malformed or if the username of
      the sender was empty

    Other behaviour of that server:

    * The administrators and silenced users were kept after a restart
    * ``silence`` did not take a duration. The server also had a separate timed
      silence, which was not kept after a restart
    * When registration was disabled, logging in with an unknown username
      returned ``SVRPRIVATE``. Registration was enabled again after a restart

    Later clients (156 and 157) sent this message when entering
    ``/admin <subcommand> <arguments>`` in the chat. The client did not validate
    the subcommand and split the arguments on spaces, except for the following
    subcommands where the remaining text was sent as a single argument. The
    descriptions are derived from the names, how a server handled them is
    unknown:

    =====================  =========  ==========================================
    Subcommand             Arguments  Description
    =====================  =========  ==========================================
    ``adminmsg``           message    Send an announcement
    ``addallowedroom``     room name  Add a room to a list of allowed rooms
    ``removeallowedroom``  room name  Remove a room from a list of allowed rooms
    =====================  =========  ==========================================

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x3A)
        command_type: str = field(metadata={'type': string})
        arguments: list[str] = field(metadata={'type': array, 'subtype': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x3A)
        result: str = field(metadata={'type': string})


class PlaceInQueueRequest(ServerMessage):
    """Request the place in the queue of a user through the server, only used
    by client version 115. ``transfer_id`` is the ID the downloader gave to the
    transfer. Replaced by :ref:`PeerPlaceInQueueRequest`

    ``username`` is the user to send the message to in the request and the user
    who sent it in the response

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x3B)
        username: str = field(metadata={'type': string})
        transfer_id: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x3B)
        username: str = field(metadata={'type': string})
        transfer_id: int = field(metadata={'type': uint32})


class PlaceInQueueReply(ServerMessage):
    """Reply to :ref:`PlaceInQueueRequest`. ``place`` is -1 if the transfer is
    not in the queue

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x3C)
        username: str = field(metadata={'type': string})
        transfer_id: int = field(metadata={'type': uint32})
        place: int = field(metadata={'type': int32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x3C)
        username: str = field(metadata={'type': string})
        transfer_id: int = field(metadata={'type': uint32})
        place: int = field(metadata={'type': int32})


class RoomUsers(ServerMessage):
    """List of users in a room, only used by client version 115.
    ``users_slots_full`` is 1 for users that have all their upload slots in use

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x3D)
        room_id: int = field(metadata={'type': uint32})
        users: list[str] = field(metadata={'type': array, 'subtype': string})
        users_status: list[int] = field(metadata={'type': array, 'subtype': uint32})
        users_stats: list[UserStats] = field(metadata={'type': array, 'subtype': UserStats})
        users_slots_full: list[int] = field(metadata={'type': array, 'subtype': uint32})


class RoomAdded(ServerMessage):
    """Only the name of this message is known, it is listed in SoulSeekQt but no
    client was found that sends or handles it. It is presumed to be sent by the
    server

    The parameters of this message are unknown

    :status: UNKNOWN
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x3E)


class RoomRemoved(ServerMessage):
    """Only the name of this message is known, it is listed in SoulSeekQt but no
    client was found that sends or handles it. It is presumed to be sent by the
    server

    The parameters of this message are unknown

    :status: UNKNOWN
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x3F)


class RoomList(ServerMessage):
    """Request or receive the list of rooms. This message will be initially sent
    after logging on but can also be manually requested afterwards. The initial
    message after logon will only return a limited number of public rooms (only
    the rooms with 5 or more users)

    Parameter ``rooms_private`` excludes private rooms of which we are owner

    Parameter ``rooms_private_owned_user_count`` / ``rooms_private_user_count``
    should be the amount of users who have joined the private room, not the
    amount of members

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x40)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x40)
        rooms: list[str] = field(metadata={'type': array, 'subtype': string})
        rooms_user_count: list[int] = field(metadata={'type': array, 'subtype': uint32})
        rooms_private_owned: list[str] = field(metadata={'type': array, 'subtype': string})
        rooms_private_owned_user_count: list[int] = field(metadata={'type': array, 'subtype': uint32})
        rooms_private: list[str] = field(metadata={'type': array, 'subtype': string})
        rooms_private_user_count: list[int] = field(metadata={'type': array, 'subtype': uint32})
        rooms_private_operated: list[str] = field(metadata={'type': array, 'subtype': string})


class ExactFileSearch(ServerMessage):
    """Used by older clients but doesn't return anything. The ``pathname`` is
    optional but is still required to be sent

    For the message sending: The first 4 parameters are verified. The
    ``checksum`` is probably a checksum of the file, older clients used that
    name for it. ``firewalled`` probably tells whether we are unable to accept
    incoming connections

    For the message receiving: message is never seen and is based on other
    documentation (PySlsk)

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x41)
        ticket: int = field(metadata={'type': uint32})
        filename: str = field(metadata={'type': string})
        pathname: str = field(metadata={'type': string})
        filesize: int = field(metadata={'type': uint64})
        checksum: int = field(metadata={'type': uint32})
        firewalled: bool = field(metadata={'type': boolean})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x41)
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        filename: str = field(metadata={'type': string})
        pathname: str = field(metadata={'type': string})
        filesize: int = field(metadata={'type': uint64})
        checksum: int = field(metadata={'type': uint32})


class AdminMessage(ServerMessage):
    """Sent by the admin when the server is going down for example

    :status: UNKNOWN
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x42)
        message: str = field(metadata={'type': string})


class GetUserList(ServerMessage):
    """Gets a list of all users on the server

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x43)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x43)
        users: list[str] = field(metadata={'type': array, 'subtype': string})
        users_status: list[int] = field(metadata={'type': array, 'subtype': uint32})
        users_stats: list[UserStats] = field(metadata={'type': array, 'subtype': UserStats})
        users_slots_free: list[int] = field(metadata={'type': array, 'subtype': uint32})
        users_countries: list[str] = field(
            default_factory=list, metadata={'type': array, 'subtype': string, 'optional': True}
        )


class TunneledMessage(ServerMessage):
    """Tunnel a message through the server to a user

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x44)
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        code: int = field(metadata={'type': uint32})
        message: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x44)
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        code: int = field(metadata={'type': uint32})
        ip: str = field(metadata={'type': ipaddr})
        port: int = field(metadata={'type': uint32})
        message: str = field(metadata={'type': string})


class PrivilegedUsers(ServerMessage):
    """List of users with privileges sent after login

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x45)
        users: list[str] = field(metadata={'type': array, 'subtype': string})


class ToggleParentSearch(ServerMessage):
    """Indicates whether we want to receive :ref:`PotentialParents` messages
    from the server. A message should be sent to disable if we have found a
    parent

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x47)
        enable: bool = field(metadata={'type': boolean})


class ParentIP(ServerMessage):
    """IP address of the parent. Not sent by newer clients

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x49)
        ip: str = field(metadata={'type': ipaddr})


class InitDistributedConnection(ServerMessage):
    """Sent by old client versions as the first message on a second connection
    to the server, the :ref:`Login` message is sent on the other connection. The
    name and purpose are not known from any client, they are derived from the
    behaviour described here

    The second connection seems to be used for the distributed network with the
    server as parent of the client. The client automatically disconnects after
    :ref:`DistributedAliveInterval` is reached

    After an interval determined by :ref:`DistributedDistributeInterval` the
    client sends a :ref:`DistributedBroadcast` over this connection. This
    message had an empty ``path`` and ``payload``, the ``port`` was the second
    listening port these clients used

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x50)


class GetDistributedNodes(ServerMessage):
    """Get all users in the distributed network. This was used by SoulSeek NS
    to display the network as a tree. ``parent_ip`` is 0.0.0.0 for users
    without a parent

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x52)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x52)
        nodes: list[DistributedNode] = field(metadata={'type': array, 'subtype': DistributedNode})


class ParentMinSpeed(ServerMessage):
    """Minimum average upload speed, in kibibytes per second, needed to accept
    children in the distributed network. The average upload speed is the speed
    returned by :ref:`GetUserStats` for our own username

    See :ref:`max-children` for how the maximum amount of children is calculated

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x53)
        speed: int = field(metadata={'type': uint32})


class ParentSpeedRatio(ServerMessage):
    """Determines how much average upload speed is needed for each child in the
    distributed network

    See :ref:`max-children` for how the maximum amount of children is calculated

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x54)
        ratio: int = field(metadata={'type': uint32})


class SearchRoutingMode(ServerMessage):
    """Determines how searches are sent and answered, only used by client
    versions 136 to 139. The meaning of all values is not known

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x55)
        mode: int = field(metadata={'type': uint32})


class ParentInactivityTimeout(ServerMessage):
    """Timeout for the distributed parent

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x56)
        timeout: int = field(metadata={'type': uint32})


class ServerInactivityTimeout(ServerMessage):
    """Amount of seconds without activity from the server after which the client
    should disconnect from it

    Versions 136 until 154 read the value, version 156 ignores the message

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x57)
        timeout: int = field(metadata={'type': uint32})


class MinParentsInCache(ServerMessage):
    """Amount of parents (received through :ref:`PotentialParents`) we should
    keep in cache. Message has not been seen being sent by the server

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x58)
        amount: int = field(metadata={'type': uint32})


class DistributedDistributeInterval(ServerMessage):
    """Amount of seconds a client should wait before announcing with a
    :ref:`DistributedBroadcast` that it has room for more children. Clients used
    600 seconds by default

    Used by client versions 135 until 139

    :status: DEPRECATED, DEFUNCT"""

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x59)
        interval: int = field(metadata={'type': uint32})


class DistributedAliveInterval(ServerMessage):
    """Interval at which a :ref:`DistributedPing` message should be sent to the
    children

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x5A)
        interval: int = field(metadata={'type': uint32})


class AddPrivilegedUser(ServerMessage):
    """Sent by the server to mark a single user as privileged, in addition to the
    users in the :ref:`PrivilegedUsers` list

    Handled by SoulSeek NS 157 and older clients, not handled by SoulSeekQt

    :status: UNKNOWN
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x5B)
        username: str = field(metadata={'type': string})


class CheckPrivileges(ServerMessage):
    """Checks whether the requesting user has privileges, ``time_left`` will
    be ``0`` in case the user has no privileges, time left in seconds otherwise

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x5C)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x5C)
        time_left: int = field(metadata={'type': uint32})


class EmbeddedDistributedMessage(ServerMessage):
    """Distributed message sent by the server to the branch root. The branch
    root handles the message itself and passes it on to its children. This can
    be any distributed message, but the only one the server is known to send is
    the :ref:`DistributedSearchRequest`

    The ``distrib_message`` contains the code of the distributed message
    followed by its contents. The length of the distributed message is not
    included and should be added before passing it on

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x5D)
        distrib_message: bytes = field(metadata={'type': rawbytes})

        def to_distributed_message(self) -> bytes:
            """Returns the serialized message that should be sent to the children"""
            return uint32(len(self.distrib_message)).serialize() + self.distrib_message


class AcceptChildren(ServerMessage):
    """Tell the server whether or not we are accepting any distributed children,
    the server *should* take this into account when sending
    :ref:`PotentialParents` messages to other peers. See :ref:`max-children` for
    how this is determined

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x64)
        accept: bool = field(metadata={'type': boolean})


class PotentialParents(ServerMessage):
    """List of potential parents, used in distributed network

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x66)
        entries: list[PotentialParent] = field(metadata={'type': array, 'subtype': PotentialParent})


class WishlistSearch(ServerMessage):
    """Perform a wishlist search. The interval at which a client should send
    this message is determined by the :ref:`WishlistInterval` message

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x67)
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class WishlistInterval(ServerMessage):
    """The server lets us know at what interval we should perform wishlist
    searches (:ref:`WishlistSearch`). Sent by the server after logon

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x68)
        interval: int = field(metadata={'type': uint32})


class GetSimilarUsers(ServerMessage):
    """Get a list of similar users

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x6E)

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x6E)
        users: list[SimilarUser] = field(metadata={'type': array, 'subtype': SimilarUser})


class GetItemRecommendations(ServerMessage):
    """Get a list of recommendations based on a single interest

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x6F)
        item: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x6F)
        item: str = field(metadata={'type': string})
        recommendations: list[Recommendation] = field(metadata={'type': array, 'subtype': Recommendation})


class GetItemSimilarUsers(ServerMessage):
    """Get a list of similar users based on a single interest

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x70)
        item: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x70)
        item: str = field(metadata={'type': string})
        usernames: list[str] = field(metadata={'type': array, 'subtype': string})


class RoomTickers(ServerMessage):
    """List of chat room tickers (room wall)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x71)
        room: str = field(metadata={'type': string})
        tickers: list[RoomTicker] = field(metadata={'type': array, 'subtype': RoomTicker})


class RoomTickerAdded(ServerMessage):
    """A ticker has been added to the room (room wall)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x72)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})
        ticker: str = field(metadata={'type': string})


class RoomTickerRemoved(ServerMessage):
    """A ticker has been removed from the room (room wall)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x73)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})


class SetRoomTicker(ServerMessage):
    """Add or update a ticker for a room (room wall)

    .. note::

        An empty ``ticker`` value is not allowed in most clients. However, the
        server does accept it and clears the ticker from the room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x74)
        room: str = field(metadata={'type': string})
        ticker: str = field(metadata={'type': string})


class AddHatedInterest(ServerMessage):
    """Adds a hated interest. This is used when requesting recommendations
    (eg.: :ref:`GetRecommendations`, ...)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x75)
        hated_interest: str = field(metadata={'type': string})


class RemoveHatedInterest(ServerMessage):
    """Removes a hated interest previously added with :ref:`AddHatedInterest`
    message

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x76)
        hated_interest: str = field(metadata={'type': string})


class RoomSearch(ServerMessage):
    """Perform a search query on all users in the given room, this can only be
    performed if the room was joined first. The server will send a
    :ref:`FileSearch` to every user in the requested room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x78)
        room: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class SendUploadSpeed(ServerMessage):
    """Sent to the server right after an upload completed. ``speed`` parameter
    should be in bytes per second. This should not be the global average upload
    speed but rather the upload speed for that particular transfer. After this
    message has been sent the server will recalculate the average speed and
    increase the amount of uploads for your user

    In exception cases, for example if a transfer was failed midway then
    resumed, only the speed of the resumed part is taken into account. However
    this might be client dependent

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x79)
        speed: int = field(metadata={'type': uint32})


class GetUserPrivileges(ServerMessage):
    """Retrieve whether a user has privileges

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x7A)
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x7A)
        username: str = field(metadata={'type': string})
        privileged: bool = field(metadata={'type': boolean})


class GiveUserPrivileges(ServerMessage):
    """Gift a user privileges. This only works if the user sending the message
    has privileges and needs to be less than what the gifting user has left,
    part of its privileges will be taken

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x7B)
        username: str = field(metadata={'type': string})
        days: int = field(metadata={'type': uint32})


class PrivilegesNotification(ServerMessage):
    """Informs a user of privileges. SoulSeek NS 157 sends this after logging in
    with its own username and an increasing ``notification_id``

    When SoulSeek NS 157 receives this message it marks the user as privileged
    and responds with :ref:`PrivilegesNotificationAck` using the same parameters

    It is not known which users the server sends this message to. SoulSeekQt
    does not send or handle this message

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x7C)
        notification_id: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x7C)
        notification_id: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})


class PrivilegesNotificationAck(ServerMessage):
    """Acknowledges a :ref:`PrivilegesNotification`, ``notification_id`` is the
    value from that message. The response does not contain the username

    SoulSeekQt does not send or handle this message

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x7D)
        notification_id: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x7D)
        notification_id: int = field(metadata={'type': uint32})


class BranchLevel(ServerMessage):
    """Notify the server which branch level we are at in the distributed network

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x7E)
        level: int = field(metadata={'type': uint32})


class BranchRoot(ServerMessage):
    """Notify the server who our branch root user is in the distributed network

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x7F)
        username: str = field(metadata={'type': string})


class DeliveryReport(ServerMessage):
    """Used by the server to measure the delivery of messages in the distributed
    network

    When SoulSeek NS 157 receives a ``report_id`` higher than the previous one
    it sends the same value back to the server and passes it on to its children.
    SoulSeekQt only logs this message

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x80)
        report_id: int = field(metadata={'type': uint32})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x80)
        report_id: int = field(metadata={'type': uint32})


class ChildDepth(ServerMessage):
    """Notify the server of the depth of the distributed tree below us. See
    :ref:`DistributedChildDepth` for how the ``depth`` is determined

    .. note::

        SoulSeekQt sends the ``depth`` as a ``uint8``

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x81)
        depth: int = field(metadata={'type': uint32})


class ResetDistributed(ServerMessage):
    """Server requests to reset our parent and children

    SoulSeek NS 157 only disconnects from its parent when receiving this message
    and SoulSeekQt ignores it

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x82)


class Flood(ServerMessage):
    """The purpose of this message is unknown. SoulSeek NS 157 only increases a
    counter when receiving this message and ignores the ``value``. SoulSeekQt
    does not handle this message

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x83)
        value: int = field(metadata={'type': uint32})


class BanUser(ServerMessage):
    """Notify the server that a user has been banned from downloading. The ban
    itself is a local preference of the client

    Clients starting from 157 test 10 sent this message when using the
    ``Ban User`` option in the menu of a user. No message was sent when
    unbanning the user. SoulSeekQt contains the message but it is not known if
    it is ever sent

    What the server does with this message is unknown

    :status: UNKNOWN
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x84)
        username: str = field(metadata={'type': string})


class PrivateRoomMembers(ServerMessage):
    """List of all members that are part of the private room (excludes owner)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x85)
        room: str = field(metadata={'type': string})
        usernames: list[str] = field(metadata={'type': array, 'subtype': string})


class PrivateRoomGrantMembership(ServerMessage):
    """Add another user to the private room. Only operators and the owner can
    add members to a private room

    This message is also received by all other members in the private room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x86)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x86)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})


class PrivateRoomRevokeMembership(ServerMessage):
    """Remove another user from the private room. Operators can remove regular
    members but not other operators or the owner. The owner can remove anyone
    aside from himself (see :ref:`PrivateRoomDropOwnership`)

    This message is also received by all other members in the private room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x87)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x87)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})


class PrivateRoomDropMembership(ServerMessage):
    """Drops membership of a private room, this will not do anything for the
    owner of the room. See :ref:`PrivateRoomDropOwnership` for owners

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x88)
        room: str = field(metadata={'type': string})


class PrivateRoomDropOwnership(ServerMessage):
    """Drops ownership of a private room, this disbands the entire room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x89)
        room: str = field(metadata={'type': string})


class PrivateRoomTransferOwnership(ServerMessage):
    """Transfer the ownership of a private room to another user. See
    :ref:`PrivateRoomDropOwnership` for giving up ownership

    The parameters are a guess and the server does not respond to this message

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x8A)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})


class PrivateRoomMembershipGranted(ServerMessage):
    """Received when the current user has been granted membership to a private
    room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x8B)
        room: str = field(metadata={'type': string})


class PrivateRoomMembershipRevoked(ServerMessage):
    """Received when the current user had its membership revoked from a private
    room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x8C)
        room: str = field(metadata={'type': string})


class TogglePrivateRoomInvites(ServerMessage):
    """Enables or disables private room invites (through
    :ref:`PrivateRoomGrantMembership`)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x8D)
        enable: bool = field(metadata={'type': boolean})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x8D)
        enabled: bool = field(metadata={'type': boolean})


class NewPassword(ServerMessage):
    """Modifies the user's password. The server repeats the password when it was
    changed

    The response contains a password as well. When exactly the server sends it
    has not been verified

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x8E)
        password: str = field(repr=False, metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x8E)
        password: str = field(repr=False, metadata={'type': string})


class PrivateRoomGrantOperator(ServerMessage):
    """Grant operator privileges to a member in a private room. This message
    will also be received by all other members in the room (irrelevant of if
    they are online or not)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x8F)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x8F)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})


class PrivateRoomRevokeOperator(ServerMessage):
    """Revoke operator privileges from a member in a private room. This message
    will also be received by all other members in the room (irrelevant of if
    they are online or not)

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x90)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x90)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})


class PrivateRoomOperatorGranted(ServerMessage):
    """Received when granted operator privileges in a private room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x91)
        room: str = field(metadata={'type': string})


class PrivateRoomOperatorRevoked(ServerMessage):
    """Received when operator privileges in a private room were revoked

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x92)
        room: str = field(metadata={'type': string})


class PrivateRoomDropOperator(ServerMessage):
    """Drops our own operator privileges in a private room, membership of the
    room is kept. See :ref:`PrivateRoomRevokeOperator` for revoking those of
    another member

    This message is functionally correct but not exposed through any known
    clients

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x93)
        room: str = field(metadata={'type': string})


class PrivateRoomOperators(ServerMessage):
    """List of operators for a private room

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x94)
        room: str = field(metadata={'type': string})
        usernames: list[str] = field(metadata={'type': array, 'subtype': string})


class PrivateChatMessageUsers(ServerMessage):
    """Send a private message to a list of users. This message will only be
    received by users who have added you using the :ref:`AddUser` message first

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x95)
        usernames: list[str] = field(metadata={'type': array, 'subtype': string})
        message: str = field(metadata={'type': string})


class EnablePublicChat(ServerMessage):
    """Enables public chat, see :ref:`PublicChatMessage`

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x96)


class DisablePublicChat(ServerMessage):
    """Disables public chat, see :ref:`PublicChatMessage`

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x97)


class PublicChatMessage(ServerMessage):
    """When public chat is enabled all messages sent to public rooms will also
    be sent to us using this message. Use :ref:`EnablePublicChat` and
    :ref:`DisablePublicChat` to disable or enable receiving these messages

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x98)
        room: str = field(metadata={'type': string})
        username: str = field(metadata={'type': string})
        message: str = field(metadata={'type': string})


class GetSearchCorrelations(ServerMessage):
    """Usually this is sent by the client right after the :ref:`FileSearch`
    message using the same ``query`` to retrieve the search terms related to
    that query

    The server is known to return an empty list since at least 2018

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x99)
        query: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x99)
        query: str = field(metadata={'type': string})
        correlations: list[SearchCorrelation] = field(metadata={'type': array, 'subtype': SearchCorrelation})


class ExcludedSearchPhrases(ServerMessage):
    """Optionally sent by the server after logging on. Search results containing
    at least one of the phrases (exact match, case insensitive) should be
    filtered out before being sent

    It is highly recommended to take this filtering into account as not doing so
    could jeopardize the network

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0xA0)
        phrases: list[str] = field(metadata={'type': array, 'subtype': string})


class RoomNotFound(ServerMessage):
    """The room does not exist (anymore), used when rooms had a numeric ID

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x03E8)
        room_id: int = field(metadata={'type': uint32})


class CannotConnect(ServerMessage):
    """Indicates an indirect connection attempt failed

    The request message should be sent to the server after we received a
    :ref:`ConnectToPeer` message but the connection attempt failed

    The response will be received from the server if we sent out a
    :ref:`ConnectToPeer` message but the target user failed to connect to us

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x03E9)
        ticket: int = field(metadata={'type': uint32})
        username: str = field(metadata={'type': string})

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x03E9)
        ticket: int = field(metadata={'type': uint32})


class DeprecatedCannotCreateRoom(ServerMessage):
    """Sent by the server when a room could not be created. SoulSeekQt does not
    handle this message, see :ref:`CannotCreateRoom` for the message currently
    in use

    Client versions 115 and below expect different parameters: an unused
    ``uint32``, the name of the room and a reason

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x03EA)
        room: str = field(metadata={'type': string})


class CannotCreateRoom(ServerMessage):
    """Sent by the server when attempting to create/join a private room which
    already exists or the user is not a member of

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Response(MessageDataclass):
        MESSAGE_ID = uint32(0x03EB)
        room: str = field(metadata={'type': string})
