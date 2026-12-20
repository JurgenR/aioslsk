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
