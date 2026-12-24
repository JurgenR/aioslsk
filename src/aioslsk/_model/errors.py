"""Errors that the public API raises"""

from __future__ import annotations

from pathlib import Path

from .transfers import FailureInfo
from .types import TransferId

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'ClientStoppedError',
    'DataDirLockedError',
    'DownloadRestartedError',
    'InvalidTransferOperation',
    'ListenError',
    'PeerError',
    'RequestTimeoutError',
    'RoomJoinError',
    'ServerRefusedError',
    'ShareError',
    'StoreError',
    'StoreVersionError',
    'SubscriptionOverflowError',
    'TransferAbortedError',
    'TransferError',
    'TransferFailedError',
    'TransferRemovedError',
    'UnsafeDownloadPathError',
]


class AioSlskError(Exception):
    """Base class of the errors of this library"""


class AuthenticationError(AioSlskError):
    """The server refused the login"""

    def __init__(self, reason: str = '') -> None:
        super().__init__(f"login refused by the server: {reason or 'no reason given'}")
        self.reason: str = reason


class RequestTimeoutError(AioSlskError):
    """A reply did not come in time"""

    def __init__(self, request: str) -> None:
        super().__init__(f"no reply to {request}")
        self.request: str = request


class NotConnectedError(AioSlskError):
    """There is no connection to the server

    It is raised when the server could not be reached by :meth:`.Client.start`,
    for a request made while the client is ``RECONNECTING``, and for a request
    whose connection was lost while it waited for the answer. The client
    connects again by itself, retry when it is ``READY``

    The server may or may not have received a request that was lost while it
    waited. A message that was not acknowledged may have been delivered, and
    a change that was not acknowledged may have been made. The cause is kept as
    ``__cause__``
    """


class ServerRefusedError(AioSlskError):
    """The server refused what was asked, and said why"""

    def __init__(self, reason: str = '') -> None:
        super().__init__(reason or "refused by the server")
        self.reason: str = reason


class RoomJoinError(ServerRefusedError):
    """The server did not let us join a room"""

    def __init__(self, room: str, reason: str = '') -> None:
        super().__init__(reason or f"cannot join room {room!r}")
        self.room: str = room


class PeerError(AioSlskError):
    """A peer could not be reached or the connection to it failed"""


class ClientStoppedError(AioSlskError):
    """The client is stopped, or stopping, and cannot do what was asked"""


class SubscriptionOverflowError(AioSlskError):
    """An event stream was not read fast enough and lost its events

    Read the state again and subscribe again
    """

    def __init__(self, maxsize: int) -> None:
        super().__init__(f"the event stream fell behind by more than {maxsize} events and was closed")
        self.maxsize: int = maxsize


class ListenError(AioSlskError):
    """The listening ports could not be opened as the settings require"""


class DataDirLockedError(AioSlskError):
    """Another client holds the data directory"""

    def __init__(self, path: Path) -> None:
        super().__init__(f"the data directory {path} is in use by another client")
        self.path: Path = path


class StoreError(AioSlskError):
    """The database cannot be opened or used

    The error of SQLite or of the file system is the ``__cause__``
    """


class StoreVersionError(StoreError):
    """The database was written by a newer version of the library

    :param found: the schema version of the database
    :param supported: the newest schema version of this library
    """

    def __init__(self, found: int, supported: int) -> None:
        super().__init__(
            f"the database has schema version {found}, this version of the library supports up to {supported}"
        )
        self.found: int = found
        self.supported: int = supported


class ShareError(AioSlskError):
    """A directory cannot be shared as the configuration says

    :param path: the shared directory
    """

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"cannot share {path} : {reason}")
        self.path: Path = path
        self.reason: str = reason


class UnsafeDownloadPathError(AioSlskError):
    """A path that the application supplied for a download leaves the
    directory it has to stay in, or is not a usable path

    :param path: what the application supplied
    """

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"unsafe download path {path!r} : {reason}")
        self.path: str = path
        self.reason: str = reason


class TransferError(AioSlskError):
    """Base class of the errors about one transfer

    :param transfer_id: the transfer that it is about
    """

    def __init__(self, transfer_id: TransferId, message: str) -> None:
        super().__init__(message)
        self.transfer_id: TransferId = transfer_id


class TransferFailedError(TransferError):
    """The transfer ended as ``FAILED``: from ``wait(raise_on_failure=True)``,
    and from a reader that asks for more than what was received

    :param failure: why it failed
    """

    def __init__(self, transfer_id: TransferId, failure: FailureInfo) -> None:
        detail = f" : {failure.message}" if failure.message else ''
        super().__init__(transfer_id, f"transfer {transfer_id} failed ({failure.reason.value}){detail}")
        self.failure: FailureInfo = failure


class TransferAbortedError(TransferError):
    """The download was aborted, there is nothing to read of it"""

    def __init__(self, transfer_id: TransferId) -> None:
        super().__init__(transfer_id, f"transfer {transfer_id} was aborted")


class DownloadRestartedError(TransferError):
    """The download began again: with ``restart()``, because the size of the
    file of the user changed, or because what was received is gone. Or the
    finished file is another one now, or was written to. What was read before
    that can be wrong
    """

    def __init__(self, transfer_id: TransferId) -> None:
        super().__init__(transfer_id, f"transfer {transfer_id} started over, what was read of it can be wrong")


class TransferRemovedError(TransferError):
    """The transfer was removed, or the handle belongs to another database"""

    def __init__(self, transfer_id: TransferId) -> None:
        super().__init__(transfer_id, f"transfer {transfer_id} was removed")


class InvalidTransferOperation(TransferError):
    """The transfer is in a state, or is of a direction, that does not allow
    what was asked, for example aborting a download that is ``COMPLETE``
    """

    def __init__(self, transfer_id: TransferId, message: str) -> None:
        super().__init__(transfer_id, message)
