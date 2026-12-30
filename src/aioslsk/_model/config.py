"""Configuration: frozen values, validated when they are built

Only the parts the library uses so far exist, the other sections are added
together with the services that read them
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
import math
import os
from pathlib import Path
import string
from types import MappingProxyType
from typing import Any, TypeVar

from .enums import BlockFlag, ListenErrorMode, OnExists, PeerConnectMode, ShareAccess
from .paths import StrPath, to_path
from .plain import from_plain, to_plain

__all__ = [
    'RESTART_SETTINGS',
    'Config',
    'Credentials',
    'DownloadConfig',
    'ExcludeRules',
    'InterestsConfig',
    'LimitsConfig',
    'NetworkConfig',
    'Reconnect',
    'RetryPolicy',
    'RoomsConfig',
    'SearchConfig',
    'SharedDirectoryConfig',
    'SharesConfig',
    'TransferConfig',
    'UserInfoConfig',
    'UsersConfig',
    'WishlistEntry',
]

T = TypeVar('T')

DEFAULT_SERVER_HOST: str = 'server.slsknet.org'
DEFAULT_SERVER_PORT: int = 2416
DEFAULT_LISTENING_PORT: int = 60000
DEFAULT_OBFUSCATED_PORT: int = 60001
MAX_PORT: int = 65535
DEFAULT_RECONNECT_DELAY: float = 10.0
DEFAULT_RECONNECT_MAX_DELAY: float = 600.0
DEFAULT_INITIAL_BACKOFF: timedelta = timedelta(seconds=10)
DEFAULT_MAX_BACKOFF: timedelta = timedelta(minutes=10)
DEFAULT_MIN_FREE_SPACE: int = 256 * 2**20
DEFAULT_PROGRESS_INTERVAL: float = 1.0
DEFAULT_UPLOAD_SLOTS: int = 2
INCOMPLETE_DIRECTORY: str = '.incomplete'
DEFAULT_EXCLUDED_NAMES: tuple[str, ...] = ('Thumbs.db', 'desktop.ini')
LAYOUT_FIELDS: frozenset[str] = frozenset({'username', 'parent', 'path'})
RESTART_SETTINGS: tuple[str, ...] = (
    'credentials',
    'network.listening_port',
    'network.obfuscated_port',
    'data_dir',
)
"""The settings that only take effect when the client starts again, as the names
of the fields from :class:`Config` with dots in between. A change of anything
in a section that is named here needs it
"""


def _check_finite(name: str, value: float) -> None:
    """Also one that is not a number: no comparison finds that"""
    try:
        finite = math.isfinite(value)

    except OverflowError:
        finite = False

    if not finite:
        raise ValueError(f"{name} must be a number that is not infinite")


def _check_port(name: str, port: int | None) -> None:
    if port is not None and not 0 <= port <= MAX_PORT:
        raise ValueError(f"{name} must be between 0 and {MAX_PORT}, got {port}")


@dataclass(frozen=True, slots=True)
class Credentials:
    """The account to log in with"""

    username: str
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LimitsConfig:
    """Speed limits in KiB/s, 0 means unlimited"""

    upload_kbps: int = 0
    download_kbps: int = 0

    def __post_init__(self) -> None:
        if self.upload_kbps < 0 or self.download_kbps < 0:
            raise ValueError("speed limits cannot be negative")


@dataclass(frozen=True, slots=True)
class Reconnect:
    """Connecting again after the connection to the server is lost

    The delay doubles with every attempt that fails, from ``initial_delay`` up
    to ``max_delay``, and it varies by 20% either way. It is never longer
    than ``max_delay``, also not with the variation
    """

    enabled: bool = True
    initial_delay: float = DEFAULT_RECONNECT_DELAY
    """Seconds before the first attempt"""
    max_delay: float = DEFAULT_RECONNECT_MAX_DELAY
    """Seconds between attempts, at most"""

    def __post_init__(self) -> None:
        _check_finite('initial_delay', self.initial_delay)
        _check_finite('max_delay', self.max_delay)
        if self.initial_delay <= 0:
            raise ValueError(f"initial_delay must be above 0, got {self.initial_delay}")
        if self.max_delay < self.initial_delay:
            raise ValueError(f"max_delay ({self.max_delay}) cannot be below initial_delay ({self.initial_delay})")


@dataclass(frozen=True, slots=True)
class NetworkConfig:
    """Connections to the server and to peers"""

    server_host: str = DEFAULT_SERVER_HOST
    server_port: int = DEFAULT_SERVER_PORT
    listening_port: int | None = DEFAULT_LISTENING_PORT
    """Port for incoming peer connections, ``None`` to not listen on one and 0
    to let the operating system pick
    """
    obfuscated_port: int | None = DEFAULT_OBFUSCATED_PORT
    """Port for incoming obfuscated peer connections, with the same values"""
    listen_error_mode: ListenErrorMode = ListenErrorMode.CLEAR
    upnp: bool = True
    """Ask the router to forward the listening ports"""
    connect_mode: PeerConnectMode = PeerConnectMode.RACE
    obfuscate: bool = False
    """Prefer the obfuscated port of a peer that has both"""
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    reconnect: Reconnect = field(default_factory=Reconnect)

    def __post_init__(self) -> None:
        _check_port('server_port', self.server_port)
        _check_port('listening_port', self.listening_port)
        _check_port('obfuscated_port', self.obfuscated_port)
        if self.listening_port is not None and self.listening_port != 0 and self.listening_port == self.obfuscated_port:
            raise ValueError(f"listening_port and obfuscated_port are both {self.listening_port}")


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """When a transfer that failed is tried again

    A transfer that fails for a reason that can pass (the peer could not be
    reached, the connection dropped) waits in the queue and is tried again
    after a delay that doubles with every failure, from ``initial_backoff`` up
    to ``max_backoff``, and varies by 20% either way, but never goes above
    ``max_backoff``. A try that moved at least one byte starts the count over
    """

    max_failures_without_progress: int | None = None
    """The failures in a row, without a byte moving in between, after which
    the transfer fails with ``ATTEMPTS_EXHAUSTED``. ``None`` retries without
    end
    """
    initial_backoff: timedelta = DEFAULT_INITIAL_BACKOFF
    max_backoff: timedelta = DEFAULT_MAX_BACKOFF

    def __post_init__(self) -> None:
        if self.max_failures_without_progress is not None and self.max_failures_without_progress < 1:
            raise ValueError(
                f"max_failures_without_progress must be at least 1 or None, got {self.max_failures_without_progress}"
            )
        if self.initial_backoff <= timedelta(0):
            raise ValueError(f"initial_backoff must be above 0, got {self.initial_backoff}")
        if self.max_backoff < self.initial_backoff:
            raise ValueError(
                f"max_backoff ({self.max_backoff}) cannot be below initial_backoff ({self.initial_backoff})"
            )


@dataclass(frozen=True, slots=True)
class DownloadConfig:
    """Where downloads go and how their files are named

    :param directory: where finished downloads are put, held as an absolute
        ``Path``. Required to download, there is no default. Read when a
        download finishes, so changing it redirects the downloads that are
        not finished
    :param layout: the directory below ``directory`` that a download goes in,
        a template with the fields ``{username}``, ``{parent}`` (the remote
        folder of the file) and ``{path}`` (the remote folders without the
        share name), separated by ``/``. ``''`` puts every file directly in
        ``directory``. It applies to the downloads that are queued after the
        change
    :param incomplete_directory: where unfinished downloads are kept, held as
        an absolute ``Path``. ``None`` is ``.incomplete`` in ``directory``
    :param on_exists: what to do when the file is there
    :param skip_existing: do not receive a file that is there already: when
        the name, or the name with a number, exists with the size that the
        peer announces, the download is complete with that file. The content
        is not compared, the protocol has nothing to do that with
    :param portable_filenames: use the rules of Windows for file names on
        every system. Without it only ``/`` and the NUL character are
        replaced on Linux and macOS
    :param min_free_space: bytes that stay free on the disk besides what the
        downloads that are running still need
    """

    directory: StrPath | None = None
    layout: str = ''
    incomplete_directory: StrPath | None = None
    on_exists: OnExists = OnExists.RENAME
    skip_existing: bool = False
    portable_filenames: bool = True
    min_free_space: int = DEFAULT_MIN_FREE_SPACE

    def __post_init__(self) -> None:
        for name in ('directory', 'incomplete_directory'):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, to_path(value, absolute=True))

        if self.min_free_space < 0:
            raise ValueError(f"min_free_space cannot be negative, got {self.min_free_space}")

        try:
            names = {name for _, name, _, _ in string.Formatter().parse(self.layout) if name is not None}
        except ValueError as exc:
            raise ValueError(f"layout {self.layout!r} is not a template : {exc}") from exc

        unknown = names - LAYOUT_FIELDS
        if unknown:
            raise ValueError(f"layout has unknown fields {sorted(unknown)}, the fields are {sorted(LAYOUT_FIELDS)}")


@dataclass(frozen=True, slots=True)
class TransferConfig:
    """Downloads and uploads

    :param progress_interval: seconds between two ``TransfersProgressed``
        events, which hold the transfers that moved bytes since the last one.
        ``0`` or less turns the event off
    :param upload_slots: files that are sent at the same time, each to another
        user. ``0`` sends nothing
    :param max_queued_files_per_user: files that one user can have waiting to
        be sent, more are refused. It is never more than 1000, also when this
        is ``None`` or higher
    :param max_queued_bytes_per_user: the same, for the size of the files
        together
    """

    download: DownloadConfig = field(default_factory=DownloadConfig)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    progress_interval: float = DEFAULT_PROGRESS_INTERVAL
    upload_slots: int = DEFAULT_UPLOAD_SLOTS
    max_queued_files_per_user: int | None = None
    max_queued_bytes_per_user: int | None = None

    def __post_init__(self) -> None:
        _check_finite('progress_interval', self.progress_interval)
        if self.upload_slots < 0:
            raise ValueError(f"upload_slots cannot be negative, got {self.upload_slots}")

        for name in ('max_queued_files_per_user', 'max_queued_bytes_per_user'):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} cannot be negative, got {value}")


@dataclass(frozen=True, slots=True)
class UserInfoConfig:
    """What others see when they look at us

    :param picture: the bytes of an image file
    """

    description: str = ''
    picture: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.description, str):
            raise ValueError(f"description is not a text : {self.description!r}")

        if self.picture is not None and not isinstance(self.picture, bytes):
            raise ValueError("picture has to be the bytes of an image")


@dataclass(frozen=True, slots=True)
class UsersConfig:
    """The users that are treated differently

    :param friends: users that are followed for as long as they are listed
    :param blocked: users that are refused, by what is refused. A user
        that maps to no flag is not blocked
    """

    friends: frozenset[str] = frozenset()
    blocked: Mapping[str, BlockFlag] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'friends', _names('friends', self.friends))
        blocked = {}
        for name, flags in dict(self.blocked).items():
            if not isinstance(name, str) or not name:
                raise ValueError(f"blocked has an invalid user name {name!r}")
            if not isinstance(flags, BlockFlag):
                raise ValueError(f"the flags of blocked user {name!r} are not a BlockFlag : {flags!r}")
            if flags:
                blocked[name] = flags

        object.__setattr__(self, 'blocked', MappingProxyType(blocked))

    def __hash__(self) -> int:
        return hash((self.friends, frozenset(self.blocked.items())))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, UsersConfig):
            return NotImplemented

        return self.friends == other.friends and dict(self.blocked) == dict(other.blocked)


@dataclass(frozen=True, slots=True)
class RoomsConfig:
    """Joining rooms

    :param auto_join: rooms that are joined every time the client has logged
        in. Empty joins none
    :param rejoin_on_reconnect: after the connection was lost, also join the
        other rooms that were joined at that moment
    """

    auto_join: tuple[str, ...] = ()
    rejoin_on_reconnect: bool = True

    def __post_init__(self) -> None:
        names = tuple(dict.fromkeys(self.auto_join))
        for name in names:
            if not isinstance(name, str) or not name:
                raise ValueError(f"auto_join has an invalid room name {name!r}")

        object.__setattr__(self, 'auto_join', names)


@dataclass(frozen=True, slots=True)
class InterestsConfig:
    """What we tell the server that we like and dislike"""

    liked: frozenset[str] = frozenset()
    hated: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        liked = _names('liked', self.liked)
        hated = _names('hated', self.hated)
        both = liked & hated
        if both:
            raise ValueError(f"{sorted(both)} cannot be both liked and hated")

        object.__setattr__(self, 'liked', liked)
        object.__setattr__(self, 'hated', hated)


@dataclass(frozen=True, slots=True)
class ExcludeRules:
    """What is not shared in any of the shared directories

    The rules do not look at upper and lower case. In a pattern ``*`` is any
    text without a ``/``, ``**`` any number of directories, ``?`` one character
    and ``[abc]`` one of the characters. A directory that is excluded is
    excluded with everything in it

    :param hidden: files and directories that the system hides: a name that
        starts with a dot on Linux and macOS, the hidden attribute on Windows
    :param names: patterns for the name of a file or a directory
    :param paths: patterns for the whole path inside a shared directory, with
        ``/`` between the names on every system, or absolute paths, which are
        held as ``Path`` and are not patterns
    """

    hidden: bool = True
    names: tuple[str, ...] = DEFAULT_EXCLUDED_NAMES
    paths: tuple[StrPath, ...] = ()

    def __post_init__(self) -> None:
        names = _sequence('names', self.names)
        for name in names:
            if not isinstance(name, str) or not name or '/' in name:
                raise ValueError(f"names has an invalid pattern {name!r}")

        paths: list[StrPath] = []
        for value in _sequence('paths', self.paths):
            raw = os.fspath(value)
            if not isinstance(raw, str) or not raw:
                raise ValueError(f"paths has an invalid path {value!r}")

            # On Windows a path without a drive starts with a backslash
            absolute = raw.startswith(('/', '~', os.sep)) or os.path.isabs(raw)
            paths.append(to_path(raw, absolute=True) if absolute else raw)

        object.__setattr__(self, 'names', names)
        object.__setattr__(self, 'paths', tuple(paths))


@dataclass(frozen=True, slots=True)
class SharedDirectoryConfig:
    """A directory that is shared, with everything in it

    A directory inside another shared one can be listed as well, to give it
    another access. Its files stay in the same place for others, unless it has
    an ``alias``

    :param path: the directory, held as an absolute ``Path``. This is what
        identifies the share: another path is another share
    :param alias: the name that others see for the directory. ``None`` is the
        name of the directory itself, with a number when that is taken.
        Changing it changes the paths of all its files, so what others have
        queued from it fails
    :param access: who can see and download the files
    :param users: the users for ``ShareAccess.USERS``
    :param exclude: directories inside it that are not shared, held as
        absolute ``Path``
    """

    path: StrPath
    alias: str | None = None
    access: ShareAccess = ShareAccess.EVERYONE
    users: frozenset[str] = frozenset()
    exclude: tuple[StrPath, ...] = ()

    def __post_init__(self) -> None:
        path = to_path(self.path, absolute=True)
        exclude = tuple(to_path(excluded, absolute=True) for excluded in _sequence('exclude', self.exclude))
        for excluded in exclude:
            if excluded == path or not excluded.is_relative_to(path):
                raise ValueError(f"{excluded} is not inside {path} and cannot be excluded from it")

        object.__setattr__(self, 'exclude', exclude)
        if not _is_unicode(str(path)):
            raise ValueError(f"the path {str(path)!r} is not valid unicode and cannot be shared")

        object.__setattr__(self, 'path', path)
        object.__setattr__(self, 'access', ShareAccess(self.access))
        object.__setattr__(self, 'users', _names('users', self.users))
        if self.alias is not None:
            alias = self.alias.strip()
            if alias in ('', '.', '..') or '/' in alias or '\\' in alias or not _is_unicode(alias):
                raise ValueError(f"{self.alias!r} cannot be the alias of a shared directory")

            object.__setattr__(self, 'alias', alias)


@dataclass(frozen=True, slots=True)
class SharesConfig:
    """What is shared

    :param directories: the shared directories
    :param reveal_locked: show the directories that a user has no access to as
        locked, instead of not at all
    :param exclude: what is not shared in any of the directories
    :param follow_symlinks: share what symbolic links point to. A link to
        something in another shared directory is never followed, that has an
        access of its own
    :param scan_on_start: look for changes in the shared directories when the
        client starts. A directory that is new, or that has other rules than
        when it was scanned, is scanned in any case
    :param rescan_interval: also look for changes each time that this has
        passed, ``None`` does not
    """

    directories: tuple[SharedDirectoryConfig, ...] = ()
    reveal_locked: bool = False
    exclude: ExcludeRules = field(default_factory=ExcludeRules)
    follow_symlinks: bool = True
    scan_on_start: bool = True
    rescan_interval: timedelta | None = None

    def __post_init__(self) -> None:
        if self.rescan_interval is not None and self.rescan_interval <= timedelta():
            raise ValueError("rescan_interval must be more than 0")

        directories = tuple(self.directories)
        object.__setattr__(self, 'directories', directories)
        paths: set[str] = set()
        aliases: set[str] = set()
        for directory in directories:
            path = os.path.normcase(directory.path)
            if path in paths:
                raise ValueError(f"{directory.path} is shared more than once")

            paths.add(path)
            if directory.alias is None:
                continue

            # Others may not see the difference between upper and lower case
            alias = directory.alias.casefold()
            if alias in aliases:
                raise ValueError(f"the alias {directory.alias!r} is used by more than one shared directory")

            aliases.add(alias)


@dataclass(frozen=True, slots=True)
class WishlistEntry:
    """Something to search again and again

    :param enabled: ``False`` keeps the entry without searching it
    """

    query: str
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.query.strip() or not _is_unicode(self.query):
            raise ValueError(f"{self.query!r} is not a query")


@dataclass(frozen=True, slots=True)
class SearchConfig:
    """Our own searches, and how the ones of others are answered

    :param wishlist: what is searched again and again
    :param max_kept_results: results that one search of ours keeps, there is
        one for every user that answers. What comes after that is only counted
    :param max_results: files in one answer
    :param candidate_budget: files that one search compares with its query. A
        search for something very common can miss files because of it, a higher
        number makes such a search slower
    """

    max_results: int = 100
    candidate_budget: int = 10_000
    wishlist: tuple[WishlistEntry, ...] = ()
    max_kept_results: int = 1_000

    def __post_init__(self) -> None:
        if self.max_results < 1:
            raise ValueError("max_results must be at least 1")

        if self.candidate_budget < 1:
            raise ValueError("candidate_budget must be at least 1")

        if self.max_kept_results < 1:
            raise ValueError("max_kept_results must be at least 1")

        wishlist = _sequence('wishlist', self.wishlist)
        if len({entry.query for entry in wishlist}) != len(wishlist):
            raise ValueError("a query is in the wishlist more than once")

        object.__setattr__(self, 'wishlist', wishlist)


def _sequence(what: str, values: Iterable[T]) -> tuple[T, ...]:
    if isinstance(values, (str, os.PathLike)):
        raise ValueError(f"{what} must be a collection, not a single value")

    return tuple(values)


def _is_unicode(text: str) -> bool:
    try:
        text.encode('utf-8')

    except UnicodeEncodeError:
        return False

    return True


def incomplete_directory(config: DownloadConfig) -> Path | None:
    """Where the unfinished downloads are, ``None`` without a download directory"""
    if config.incomplete_directory is not None:
        return Path(config.incomplete_directory)

    return None if config.directory is None else Path(config.directory) / INCOMPLETE_DIRECTORY


def _names(what: str, names: Iterable[str]) -> frozenset[str]:
    if isinstance(names, str):
        raise ValueError(f"{what} must be a collection of names, not a single string")

    result = frozenset(names)
    for name in result:
        if not isinstance(name, str) or not name:
            raise ValueError(f"{what} has an invalid name {name!r}")

    return result


@dataclass(frozen=True, slots=True)
class Config:
    """Everything a user would see as a setting

    :param data_dir: where the database lives, ``str`` or ``pathlib``, held
        as an absolute ``Path``. ``None`` keeps nothing after the client has
        stopped: a temporary database is used and deleted. When it is inside a
        shared directory nothing in it is shared
    """

    credentials: Credentials
    network: NetworkConfig = field(default_factory=NetworkConfig)
    data_dir: StrPath | None = None
    transfers: TransferConfig = field(default_factory=TransferConfig)
    info: UserInfoConfig = field(default_factory=UserInfoConfig)
    users: UsersConfig = field(default_factory=UsersConfig)
    rooms: RoomsConfig = field(default_factory=RoomsConfig)
    interests: InterestsConfig = field(default_factory=InterestsConfig)
    shares: SharesConfig = field(default_factory=SharesConfig)
    search: SearchConfig = field(default_factory=SearchConfig)

    def __post_init__(self) -> None:
        if self.data_dir is not None:
            object.__setattr__(self, 'data_dir', to_path(self.data_dir, absolute=True))

        incomplete = incomplete_directory(self.transfers.download)
        if incomplete is None:
            return

        for directory in self.shares.directories:
            if Path(directory.path).is_relative_to(incomplete):
                raise ValueError(f"{directory.path} is in the directory of the incomplete downloads")

    def to_dict(self) -> dict[str, Any]:
        """All settings as what JSON can hold, for an application that keeps
        them in a file. :meth:`from_dict` makes the same configuration of it

        The password is in it as readable text. Durations are in seconds, paths
        are text and the picture is in base64
        """
        values: dict[str, Any] = to_plain(self)
        return values

    @classmethod
    def from_dict(cls, values: Mapping[str, Any]) -> Config:
        """The configuration of what :meth:`to_dict` returned, also after it
        went through JSON. A setting that is not in it has its default

        :raise ValueError: a value is not valid or there is no such setting,
            the error has the place of it
        """
        return from_plain(cls, values)
