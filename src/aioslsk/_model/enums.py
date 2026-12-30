"""Enumerations that are part of the public API"""

from __future__ import annotations

import enum


class UserStatus(enum.Enum):
    """Status of a user as the server reports it. A status that is not known
    (yet) is ``None`` where it is used, there is no member for it
    """

    OFFLINE = 0
    AWAY = 1
    ONLINE = 2


class BlockFlag(enum.Flag):
    """What is refused to a blocked user, flags can be combined"""

    NONE = 0
    MESSAGES = enum.auto()
    """Private messages from the user are dropped"""
    SHARES = enum.auto()
    """The user does not get our shares or search results"""
    UPLOADS = enum.auto()
    """The user cannot download from us"""
    ROOMS = enum.auto()
    """Messages of the user in rooms are dropped"""
    ALL = MESSAGES | SHARES | UPLOADS | ROOMS


class SearchKind(enum.Enum):
    """Whose files a search of ours is about"""

    GLOBAL = 'global'
    ROOM = 'room'
    USER = 'user'
    WISHLIST = 'wishlist'
    """Everybody, for an entry of the wishlist"""


class SearchFinishReason(enum.Enum):
    """Why a search of ours is over"""

    TIMEOUT = 'timeout'
    """Its time is over, for the wishlist because the next round begins"""
    CLOSED = 'closed'
    CLIENT_STOPPED = 'client stopped'


class ShareAccess(enum.StrEnum):
    """Who can see and download the files of a shared directory"""

    EVERYONE = 'everyone'
    FRIENDS = 'friends'
    """The friends in the configuration"""
    USERS = 'users'
    """Only the users that are listed with the directory"""


class ShareStatus(enum.Enum):
    """How far the files of a shared directory are known"""

    PENDING_SCAN = 'pending_scan'
    """It was never scanned to the end"""
    SCANNING = 'scanning'
    READY = 'ready'
    UNAVAILABLE = 'unavailable'
    """The directory could not be read, or its disk is not mounted any more.
    What was found before stays shared. When the files were moved to another
    disk on purpose, remove the directory and add it again
    """


class UploadPermission(enum.Enum):
    """Who may upload to a user, as a peer describes it"""

    NO_ONE = 0
    EVERYONE = 1
    USERS_IN_LIST = 2
    PERMITTED_LIST = 3


class RejectReason(enum.StrEnum):
    """Why a file is not sent to a user who asks for it

    The value is what the user is told. These are the texts that the clients
    on the network know, there are no others
    """

    FILE_NOT_SHARED = 'File not shared.'
    BANNED = 'Banned'
    TOO_MANY_FILES = 'Too many files'
    TOO_MANY_MEGABYTES = 'Too many megabytes'
    CANCELLED = 'Cancelled'


class RemoteSharesStatus(enum.StrEnum):
    """Where a list of shares of another user is"""

    CONNECTING = 'connecting'
    """Nothing came in yet"""
    RECEIVING = 'receiving'
    """It comes in, and what is there can be looked at"""
    COMPLETE = 'complete'
    """All of it is there. What it says about a file is only read when it is
    asked for, and can still turn out to be damaged
    """
    PARTIALLY_COMPLETE = 'partially_complete'
    """It was cut off or is damaged, what came before that is there"""
    FAILED = 'failed'
    """There is nothing: the user could not be reached or did not answer, or
    the list ended before the first directory
    """


class RoomRole(enum.Enum):
    """What we are in a room"""

    NONE = 'none'
    MEMBER = 'member'
    OPERATOR = 'operator'
    OWNER = 'owner'


class RoomLeftReason(enum.Enum):
    """Why we are no longer in a room"""

    REQUESTED = 'requested'
    """We left, or were removed from the room"""
    DISCONNECTED = 'disconnected'
    """The session with the server ended"""


class ListenErrorMode(enum.Enum):
    """When failing to open a listening port stops the client from starting"""

    ALL = 'all'
    """Only if none of the configured ports could be opened"""
    ANY = 'any'
    """If any of the configured ports could not be opened"""
    CLEAR = 'clear'
    """If the plain (not obfuscated) port could not be opened"""


class PeerConnectMode(enum.Enum):
    """How a connection to a peer is made"""

    FALLBACK = 'fallback'
    """Connect directly first and ask the server to relay if that fails"""
    RACE = 'race'
    """Try both at once, the first one to connect is used"""


class ClientState(enum.Enum):
    """Where the client is in its life, ``Client.state``"""

    STOPPED = 'stopped'
    CONNECTING = 'connecting'
    LOGGING_IN = 'logging in'
    READY = 'ready'
    RECONNECTING = 'reconnecting'
    DISCONNECTED = 'disconnected'
    """Running without a session with the server and not reconnecting by
    itself: the listener stays open and transfers over existing peer
    connections go on. ``Client.connect()`` leaves it, ``Client.stop()`` ends
    everything
    """
    STOPPING = 'stopping'


class StateReason(enum.Enum):
    """Why the state changed, where the change needs an explanation"""

    REQUESTED = 'requested'
    """The application stopped the client"""
    KICKED = 'kicked'
    """The same account logged in elsewhere, connecting again would kick that
    login in turn
    """
    REFUSED = 'refused'
    """The server closed the connection before it answered the login, which is
    what it does to an address that is banned. Connecting again extends a ban
    """
    AUTHENTICATION_FAILED = 'authentication failed'
    """Logging in again after the connection was lost was refused"""
    CONNECTION_LOST = 'connection lost'
    """The connection to the server dropped and reconnecting is turned off"""
    INTERNAL_ERROR = 'internal error'
    """A failure the library could not recover from stopped the client"""
    STOP_INCOMPLETE = 'stop incomplete'
    """The client stopped while a task that owns a resource was still running"""


class OverflowPolicy(enum.Enum):
    """What happens to an event subscription that does not keep up"""

    RAISE = 'raise'
    """The subscription ends and its next read raises
    ``SubscriptionOverflowError``. For anything that mirrors state: read the
    state again and subscribe again
    """
    DROP_OLDEST = 'drop oldest'
    """The oldest queued events are discarded and counted"""
    COALESCE = 'coalesce'
    """A queued progress event is replaced by a newer one about the same
    thing. Events that cannot be merged are queued, and when the queue is
    still full the subscription overflows as with ``RAISE``
    """


class TransferDirection(enum.StrEnum):
    """Whether we receive a file or send it"""

    DOWNLOAD = 'download'
    UPLOAD = 'upload'


class TransferState(enum.StrEnum):
    """Where a transfer is in its life"""

    QUEUED = 'queued'
    """Waiting: for a local slot, in the queue of the peer, for the peer to
    come online or for the next retry
    """
    CONNECTING = 'connecting'
    TRANSFERRING = 'transferring'
    PAUSED = 'paused'
    COMPLETE = 'complete'
    FAILED = 'failed'
    ABORTED = 'aborted'


class TransferFailure(enum.StrEnum):
    """What kind of failure ended or interrupted a transfer"""

    CONNECTION_FAILED = 'connection_failed'
    INTERRUPTED = 'interrupted'
    FILE_NOT_SHARED = 'file_not_shared'
    REMOTE_REJECTED = 'remote_rejected'
    REMOTE_READ_ERROR = 'remote_read_error'
    LOCAL_IO_ERROR = 'local_io_error'
    INSUFFICIENT_SPACE = 'insufficient_space'
    BLOCKED = 'blocked'
    ATTEMPTS_EXHAUSTED = 'attempts_exhausted'


class QueueLocation(enum.StrEnum):
    """Who holds the transfer in its queue"""

    LOCAL = 'local'
    """We do: an upload, or a download that is not remotely queued"""
    REMOTE = 'remote'
    """The peer does: a download that is remotely queued. It was requested and
    the peer did not refuse it, a peer does not confirm it
    """


class QueueWait(enum.StrEnum):
    """What a queued transfer waits for"""

    SLOT = 'slot'
    PEER_ONLINE = 'peer_online'
    RETRY = 'retry'
    TEMPORARILY_REFUSED = 'temporarily_refused'
    """The user does not want it in the queue for now, because there is too
    much in it already or because their client is closing. It is asked for
    again by itself
    """


class AttemptStep(enum.StrEnum):
    """Where the try in progress of a transfer is, as the snapshot shows it"""

    NEGOTIATING = 'negotiating'
    """Asking and answering, until both sides agree to send the file"""
    AWAITING_CONNECTION = 'awaiting_connection'
    """Waiting for the connection that carries the file"""
    EXCHANGING_OFFSET = 'exchanging_offset'
    TRANSFERRING = 'transferring'


class OnExists(enum.StrEnum):
    """What a finished download does when a file with its name is there"""

    RENAME = 'rename'
    """Take the next free name: ``name (1).ext``, ``name (2).ext``"""
    OVERWRITE = 'overwrite'
    """Replace the file"""
