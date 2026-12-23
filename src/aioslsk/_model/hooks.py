"""Hooks that the application supplies as code"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .enums import RejectReason
from .paths import StrPath
from .shares import AudioAttributes
from .transfers import TransferSnapshot
from .users import UserSnapshot

__all__ = [
    'Allow',
    'AttributeExtractor',
    'Destination',
    'DestinationPolicy',
    'DestinationRequest',
    'Reject',
    'UploadPolicy',
    'UploadRequest',
]


@dataclass(frozen=True, slots=True)
class DestinationRequest:
    """What a destination policy is asked about"""

    username: str
    remote_path: str
    size: int | None
    """From the search or browse result, when the caller passed it"""


@dataclass(frozen=True, slots=True)
class Destination:
    """Where a policy puts a download

    The ``directory`` is the policy's own: it is checked to stay inside the
    download directory, but its names are not changed, so a policy that builds
    them from what a peer sent has to use ``sanitize_path_component``. The
    ``filename`` is made safe like any file name, under the setting for
    portable names, and room is left for a number
    """

    directory: StrPath
    """Relative to the download directory"""
    filename: str | None = None
    """One name without a separator, ``None`` keeps the remote name"""


DestinationPolicy = Callable[[DestinationRequest], Destination]
"""Called once when a download is queued. It does no I/O"""

AttributeExtractor = Callable[[Path], AudioAttributes | None]
"""Reads the attributes of a shared file, ``None`` when it is not audio. It is
called in a thread

When it raises the file is shared without attributes. It can have a ``version``,
a ``str``: when that is another than the last time, all files are read again
"""


@dataclass(frozen=True, slots=True)
class UploadRequest:
    """A file that a user asks for and has access to

    :param size: in bytes, when it was scanned
    """

    username: str
    remote_path: str
    local_path: Path
    size: int


@dataclass(frozen=True, slots=True)
class Allow:
    """The user can have the file"""


@dataclass(frozen=True, slots=True)
class Reject:
    """The user cannot have the file, and is told why"""

    reason: RejectReason = RejectReason.FILE_NOT_SHARED


class UploadPolicy(Protocol):
    """Decides who gets our files, and who gets them first

    Both methods are called on the event loop, for every request and every time
    that an upload can start, so they have to be fast. The status and the
    statistics of a user are ``None`` as long as the server has not told them,
    which is common for somebody who asks for the first time
    """

    def allow(self, request: UploadRequest, user: UserSnapshot) -> Allow | Reject:
        """Whether the user can have a file. It is asked again for the files
        that wait, when the shares or the blocked users change. The user is
        refused when it raises
        """

    def rank(self, upload: TransferSnapshot, user: UserSnapshot) -> int:
        """The highest goes first, and with the same rank whoever waits the
        longest. It is asked for the first upload of every user that waits
        """
