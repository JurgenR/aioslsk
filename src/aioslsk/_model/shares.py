"""Values about the shared files"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .enums import ShareAccess, ShareStatus
from .types import ShareId

__all__ = [
    'AudioAttributes',
    'DirectoryListing',
    'RemoteDirectory',
    'RemoteFile',
    'ScanIssue',
    'ScanResult',
    'SearchMatches',
    'ShareScanResult',
    'ShareStats',
    'SharedDirectorySnapshot',
    'SharedFile',
    'SharesListing',
]


@dataclass(frozen=True, slots=True)
class AudioAttributes:
    """What is known about an audio file, ``None`` for what is not"""

    bitrate: int | None = None
    """In kbit/s"""
    duration: int | None = None
    """In seconds"""
    vbr: bool | None = None
    """Whether the bitrate is variable"""
    sample_rate: int | None = None
    """In Hz"""
    bit_depth: int | None = None


@dataclass(frozen=True, slots=True)
class ScanIssue:
    """Something that a scan could not share, and why"""

    path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class ShareScanResult:
    """What a scan found in one shared directory

    :param status: ``PENDING_SCAN`` when the scan did not get to the end of it
    """

    share_id: ShareId
    path: Path
    status: ShareStatus
    added: int
    updated: int
    removed: int
    unchanged: int


@dataclass(frozen=True, slots=True)
class ScanResult:
    """What a scan did

    :param metadata_read: files whose attributes were read
    :param metadata_failed: files whose attributes could not be read, they are
        shared without
    :param excluded: files and directories that a rule excludes
    :param skipped: files and directories that could not be shared
    :param errors: what was skipped and why, the first 1000
    :param cancelled: it was stopped before the end. What was found until then
        is shared
    """

    started_at: datetime
    duration: timedelta
    shares: tuple[ShareScanResult, ...]
    metadata_read: int
    metadata_failed: int
    excluded: int
    skipped: int
    errors: tuple[ScanIssue, ...]
    cancelled: bool


@dataclass(frozen=True, slots=True)
class SharedDirectorySnapshot:
    """A shared directory as it was at one moment

    :param alias: the name that others see for it, with the shared directory
        that it is in before it when it has no name of its own
    :param alias_is_default: the configuration has no alias for it
    :param folders: the folders with files in them
    :param size: of all files together, in bytes
    :param last_scan: when a scan got to the end of it
    :param last_error: why the last scan could not read it
    """

    id: ShareId
    path: Path
    alias: str
    alias_is_default: bool
    access: ShareAccess
    users: frozenset[str]
    exclude: tuple[Path, ...]
    status: ShareStatus
    folders: int
    files: int
    size: int
    last_scan: datetime | None
    last_error: str | None


@dataclass(frozen=True, slots=True)
class ShareStats:
    """How much is shared

    :param folders: the folders with files in them
    :param size: of all files together, in bytes
    :param public_folders: the ones that somebody unknown sees, this is what
        the server is told
    """

    folders: int
    files: int
    size: int
    public_folders: int
    public_files: int


@dataclass(frozen=True, slots=True)
class SharedFile:
    """A file that is shared

    :param remote_path: the path that others see and ask for
    :param size: in bytes, when it was scanned
    :param modified: when it was last changed, when it was scanned
    :param extension: in lower case and without the dot, empty when there is
        none
    """

    remote_path: str
    local_path: Path
    share_id: ShareId
    size: int
    modified: datetime
    extension: str
    attributes: AudioAttributes


@dataclass(frozen=True, slots=True)
class RemoteFile:
    """A shared file as others see it

    :param remote_path: the path to ask for it with
    :param size: in bytes
    :param extension: in lower case and without the dot, empty when there is
        none
    """

    remote_path: str
    size: int
    extension: str
    attributes: AudioAttributes


@dataclass(frozen=True, slots=True)
class RemoteDirectory:
    """A directory in a list of shares that is kept on disk

    :param path: the whole path, such as ``Music\\Artist``
    :param name: the last part of it
    :param files: the files directly in it
    :param locked_files: the ones that we are told about, but have no access to
    :param sent: the user has it in the list. Otherwise only something that is
        in it came in, until now
    """

    path: str
    name: str
    files: int
    locked_files: int
    sent: bool


@dataclass(frozen=True, slots=True)
class DirectoryListing:
    """The files that are directly in a remote directory. It has no files when
    there is no such directory, or when it may not be seen
    """

    directory: str
    files: tuple[RemoteFile, ...]


@dataclass(frozen=True, slots=True)
class SharesListing:
    """Everything that a user shares, as far as the user tells us

    :param directories: also the ones that only have other directories in them
    :param locked: directories that we are told about, but have no access to
    """

    username: str
    directories: tuple[DirectoryListing, ...]
    locked: tuple[DirectoryListing, ...]


@dataclass(frozen=True, slots=True)
class SearchMatches:
    """The files that match a search

    :param locked: files that the user is told about, but has no access to
    """

    files: tuple[RemoteFile, ...]
    locked: tuple[RemoteFile, ...]
