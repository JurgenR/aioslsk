"""Errors that the public API raises"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'ClientStoppedError',
    'DataDirLockedError',
    'ListenError',
    'PeerError',
    'RequestTimeoutError',
    'StoreError',
    'StoreVersionError',
    'SubscriptionOverflowError',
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


class UnsafeDownloadPathError(AioSlskError):
    """A path that the application supplied for a download leaves the
    directory it has to stay in, or is not a usable path

    :param path: what the application supplied
    """

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"unsafe download path {path!r} : {reason}")
        self.path: str = path
        self.reason: str = reason
