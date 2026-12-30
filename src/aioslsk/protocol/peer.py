"""Messages exchanged between peers over a peer (``P``) connection

See :mod:`aioslsk.protocol.messages` for the full list of messages.
"""

from dataclasses import dataclass, field

from .base import PeerMessage
from .primitives import (
    AttributeTranslationTableEntry,
    DirectoryData,
    FileData,
    MessageDataclass,
    array,
    boolean,
    bytearr,
    int32,
    string,
    uint32,
    uint64,
    uint8,
)


class PeerChatMessage(PeerMessage):
    """Chat message sent directly to another user. Replaced by
    :ref:`PrivateChatMessage`

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x01)
        message: str = field(metadata={'type': string})


class PeerSharesRequest(PeerMessage):
    """Request all shared files/directories from a peer

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x04)
        # Museek docs: PeerSharesReply has an unknown uint32. The assumption is
        # that this is actually a ticket number that was supposed to be passed
        # with this message. The Windows clients appear to accept this ticket
        # number: they will send a reply if a ticket is set but only if this
        # ticket is a uint32, sending the ticket as a uint64 will be rejected.
        # Sending this ticket has no impact on the ticket in PeerSharesReply: it
        # will always be 0
        ticket: int | None = field(default=None, metadata={'type': uint32, 'optional': True})


class PeerSharesReply(PeerMessage):
    """Response to PeerSharesRequest. The response should include empty parent
    directories

    The ``attribute_translation_table`` was used by SoulSeek NS 156 and 157.
    SoulSeekQt always sends an empty table and ignores the table it receives,
    for more information see: :ref:`attribute-information`

    The content of the payload is compressed using zlib

    .. code-block::

        0                   1                   2                   3
        0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                            Length                             |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                          Message ID                           |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                                                               |
        /                   Payload (zlib compressed)                   /
        |                                                               |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x05)
        COMPRESSED = True
        directories: list[DirectoryData] = field(metadata={'type': array, 'subtype': DirectoryData})
        attribute_translation_table: list[AttributeTranslationTableEntry] = field(
            default_factory=list, metadata={'type': array, 'subtype': AttributeTranslationTableEntry, 'optional': True}
        )
        locked_directories: list[DirectoryData] | None = field(
            default=None, metadata={'type': array, 'subtype': DirectoryData, 'optional': True}
        )


class DeprecatedPeerTransferRequest(PeerMessage):
    """Transfer request of a client older than version 043. The clients that
    were examined always reject it using :ref:`PeerUnsupportedProtocol`, the
    meaning of the parameters is mostly unknown. The value of ``ticket`` is
    used in the response

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x06)
        unknown: int = field(metadata={'type': uint32})
        ticket: int = field(metadata={'type': uint32})


class PeerUnsupportedProtocol(PeerMessage):
    """Response to :ref:`DeprecatedPeerTransferRequest`. ``allowed`` is always
    false and ``reason`` is always ``Unsupported protocol``

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x07)
        ticket: int = field(metadata={'type': uint32})
        allowed: bool = field(metadata={'type': boolean})
        reason: str = field(metadata={'type': string})


class PeerSearchRequest(PeerMessage):
    """Search for files on another user, the response is a
    :ref:`PeerSearchReply`. No longer sent since client version 154, version 156
    still responds to it

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x08)
        ticket: int = field(metadata={'type': uint32})
        query: str = field(metadata={'type': string})


class PeerSearchReply(PeerMessage):
    """Response to a search request

    The ``attribute_translation_table`` was used by SoulSeek NS 156 and 157.
    SoulSeekQt always sends an empty table and ignores the table it receives,
    for more information see: :ref:`attribute-information`

    The content of the payload is compressed using zlib

    .. code-block::

        0                   1                   2                   3
        0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                            Length                             |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                          Message ID                           |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                                                               |
        /                   Payload (zlib compressed)                   /
        |                                                               |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x09)
        COMPRESSED = True
        username: str = field(metadata={'type': string})
        ticket: int = field(metadata={'type': uint32})
        results: list[FileData] = field(metadata={'type': array, 'subtype': FileData})
        has_slots_free: bool = field(metadata={'type': boolean})
        avg_speed: int = field(metadata={'type': uint32})
        queue_size: int = field(metadata={'type': uint32})
        attribute_translation_table: list[AttributeTranslationTableEntry] = field(
            default_factory=list, metadata={'type': array, 'subtype': AttributeTranslationTableEntry, 'optional': True}
        )
        locked_results: list[FileData] | None = field(
            default=None, metadata={'type': array, 'subtype': FileData, 'optional': True}
        )


class PeerRoomInvitation(PeerMessage):
    """Invite another user to a room, used when rooms had a numeric ID.
    ``password`` is the password of the room

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0A)
        room_id: int = field(metadata={'type': uint32})
        password: str = field(repr=False, metadata={'type': string})


class PeerCancelTransfer(PeerMessage):
    """Remove a transfer from the queue of the other user. ``is_upload`` is
    true if the transfer is an upload for the receiver of this message

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0D)
        is_upload: bool = field(metadata={'type': boolean})
        filename: str = field(metadata={'type': string})


class PeerTransferCancelled(PeerMessage):
    """Notify the other user that a queued transfer was cancelled. The value of
    ``selector`` indicates in which queue the transfer should be

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0E)
        selector: int = field(metadata={'type': uint8})
        filename: str = field(metadata={'type': string})


class PeerUserInfoRequest(PeerMessage):
    """Request information from the peer

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x0F)


class PeerUserInfoReply(PeerMessage):
    """Response to :ref:`PeerUserInfoRequest`. Possible values for
    ``upload_permissions`` can be found :ref:`here <table-upload-permissions>`

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x10)
        description: str = field(metadata={'type': string})
        has_picture: bool = field(metadata={'type': boolean})
        picture: bytes | None = field(default=None, metadata={'type': bytearr, 'if_true': 'has_picture'})
        upload_slots: int = field(default=0, metadata={'type': uint32})
        queue_size: int = field(default=0, metadata={'type': uint32})
        has_slots_free: bool = field(default=False, metadata={'type': boolean})
        upload_permissions: int | None = field(default=None, metadata={'type': uint32, 'optional': True})


class PeerMoveDownloadToTop(PeerMessage):
    """Used by client versions 090 to 115 when moving a download to the top.
    SoulSeekQt only lists the name of this message

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x22)
        filename: str = field(metadata={'type': string})


class DeprecatedPeerUploadFailed(PeerMessage):
    """Sent when uploading failed, used by client versions 090 to 115. Replaced
    by :ref:`PeerUploadFailed`

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x23)
        filename: str = field(metadata={'type': string})


class PeerDirectoryContentsRequest(PeerMessage):
    """Request the contents of a directory

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x24)
        ticket: int = field(metadata={'type': uint32})
        directory: str = field(metadata={'type': string})


class PeerDirectoryContentsReply(PeerMessage):
    """Reply to :ref:`PeerDirectoryContentsRequest`

    Although the returned directories is an array it will only contain one
    element and will not list files from subdirectories

    The content of the payload is compressed using zlib

    .. code-block::

        0                   1                   2                   3
        0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                            Length                             |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                          Message ID                           |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
        |                                                               |
        /                   Payload (zlib compressed)                   /
        |                                                               |
        +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x25)
        COMPRESSED = True
        ticket: int = field(metadata={'type': uint32})
        directory: str = field(metadata={'type': string})
        directories: list[DirectoryData] = field(metadata={'type': array, 'subtype': DirectoryData})


class DeprecatedPeerPlaceInQueueRequest(PeerMessage):
    """Request the place in the queue, only used by client version 109.
    Replaced by :ref:`PeerPlaceInQueueRequest`

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x26)
        filename: str = field(metadata={'type': string})


class DeprecatedPeerPlaceInQueueReply(PeerMessage):
    """Response to :ref:`DeprecatedPeerPlaceInQueueRequest`. ``place`` is -1 if
    the transfer is not in the queue

    :status: DEPRECATED, DEFUNCT
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x27)
        filename: str = field(metadata={'type': string})
        place: int = field(metadata={'type': int32})


class PeerTransferRequest(PeerMessage):
    """Request to start transferring a file, the other peer responds with a
    :ref:`PeerTransferReply`. Possible values for ``direction``, from the point
    of view of the sender of the message:

    * ``0`` : The sender wants to download the file. Used by older clients,
      :ref:`PeerTransferQueue` should be used instead
    * ``1`` : The sender is ready to upload the file

    The ``ticket`` identifies the transfer and is sent again over the file
    connection

    The ``filesize`` can be omitted if the ``direction`` is ``0``, a value of
    ``0`` can be used in this case as well

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x28)
        direction: int = field(metadata={'type': uint32})
        ticket: int = field(metadata={'type': uint32})
        filename: str = field(metadata={'type': string})
        filesize: int | None = field(default=None, metadata={'type': uint64, 'optional': True})


class PeerTransferReply(PeerMessage):
    """Response message to :ref:`PeerTransferRequest`

    * If ``allowed`` is true the transfer can start. The ``filesize`` is included
      if the uploader is the one responding, otherwise it can be omitted
    * If ``allowed`` is false the ``reason`` is included. See
      :ref:`table-transfer-fail-reasons` for the known values

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x29)
        ticket: int = field(metadata={'type': uint32})
        allowed: bool = field(metadata={'type': boolean})
        filesize: int | None = field(default=None, metadata={'type': uint64, 'optional': True, 'if_true': 'allowed'})
        reason: str | None = field(default=None, metadata={'type': string, 'optional': True, 'if_false': 'allowed'})


class PeerUploadPlaceholder(PeerMessage):
    """Sent by the downloader to register a file in the upload queue of the
    uploader without making it eligible to be uploaded. The upload will only be
    considered once it is queued using :ref:`PeerTransferQueue`, sending this
    message first is not required

    Differences with :ref:`PeerTransferQueue`, as seen in SoulSeek NS 157:

    * The uploader does not attempt to start the upload
    * The uploader silently ignores the message if the file path is invalid
      instead of responding with :ref:`PeerTransferQueueFailed`

    Older clients limited the number of simultaneous downloads. The message
    appears to be intended for registering interest in a file while the
    downloader has no free download slot, though some versions also sent it when
    there was one. It is not known if the position in the queue is kept when the
    file is queued afterwards

    Used by SoulSeek NS clients after version 115. Version 157 still handles the
    message but it normally does not send it, the message is not handled by
    SoulSeekQt

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x2A)
        filename: str = field(metadata={'type': string})


class PeerTransferQueue(PeerMessage):
    """Request to place the provided transfer of ``filename`` in the queue

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x2B)
        filename: str = field(metadata={'type': string})


class PeerPlaceInQueueReply(PeerMessage):
    """Response to :ref:`PeerPlaceInQueueRequest`

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x2C)
        filename: str = field(metadata={'type': string})
        place: int = field(metadata={'type': uint32})


class PeerUploadFailed(PeerMessage):
    """Sent by the uploader when an upload failed or was aborted after it was
    accepted

    The message does not contain a reason and, unlike
    :ref:`PeerTransferQueueFailed`, does not mean that the file is denied: the
    downloader can attempt to download the file again. SoulSeek NS 157 and
    SoulSeekQt limit the number of attempts

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x2E)
        filename: str = field(metadata={'type': string})


class PeerTransferQueueFailed(PeerMessage):
    """Sent by the uploader when a transfer is denied. This is usually the
    response to :ref:`PeerTransferQueue` but it can also be sent after the
    transfer was accepted, for example when the file could not be opened

    See :ref:`table-transfer-fail-reasons` for the known values of ``reason``.
    SoulSeekQt sends all of them in this message except ``Cancelled``,
    ``Complete`` and ``Queued``

    When receiving ``Too many files`` or ``Too many megabytes`` SoulSeekQt keeps
    the download queued, for any other reason the download is denied

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x32)
        filename: str = field(metadata={'type': string})
        reason: str = field(metadata={'type': string})


class PeerPlaceInQueueRequest(PeerMessage):
    """Request the place of the transfer in the queue

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x33)
        filename: str = field(metadata={'type': string})


class PeerUploadQueueNotification(PeerMessage):
    """Sent before manually uploading a file to a user, the message is followed by
    a :ref:`PeerTransferRequest`. It appears to be used to test whether a
    connection to the user can be made, no response is needed

    Sent by SoulSeek NS 156 and 157, not sent by SoulSeekQt

    :status: DEPRECATED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x34)


class PeerUploadOffer(PeerMessage):
    """Offers a file to another user. Sent by SoulSeekQt when manually uploading
    a file to a user

    If the settings of the receiver allow it, the receiver creates a download
    for the file and queues it using :ref:`PeerTransferQueue`, after which the
    transfer proceeds like any other. Otherwise the message is ignored, no
    response to the sender is known

    :status: USED
    """

    @dataclass(order=True, slots=True)
    class Request(MessageDataclass):
        MESSAGE_ID = uint32(0x3C)
        filename: str = field(metadata={'type': string})
        filesize: int = field(metadata={'type': uint64})
