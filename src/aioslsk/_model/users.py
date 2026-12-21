"""What is known about users"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .enums import BlockFlag, UploadPermission, UserStatus

__all__ = [
    'PeerAddress',
    'UserInfo',
    'UserInterests',
    'UserSnapshot',
    'UserStats',
    'UserStatusInfo',
]


@dataclass(frozen=True, slots=True)
class UserStats:
    """What the server counts for a user"""

    avg_speed: int
    """Average upload speed in bytes per second"""
    uploads: int
    shared_files: int
    shared_folders: int
    updated_at: datetime
    """When the server told us"""


@dataclass(frozen=True, slots=True)
class UserSnapshot:
    """A user that is followed, as it is now

    A user is followed while we are interested in it: ourselves, friends,
    watched users, the members of the rooms that are joined and the peers of
    transfers that are not finished
    """

    name: str
    status: UserStatus | None
    """``None`` as long as the server has not told"""
    status_updated_at: datetime | None
    privileged: bool
    stats: UserStats | None
    friend: bool
    blocked: BlockFlag
    watched: bool
    """A :class:`.Watch` is open for the user"""


@dataclass(frozen=True, slots=True)
class UserStatusInfo:
    """The answer to a request for the status of a user"""

    username: str
    status: UserStatus
    privileged: bool


@dataclass(frozen=True, slots=True)
class UserInfo:
    """What a user tells about itself when asked"""

    username: str
    description: str
    picture: bytes | None
    upload_slots: int
    queue_size: int
    has_slots_free: bool
    upload_permissions: UploadPermission | None


@dataclass(frozen=True, slots=True)
class UserInterests:
    """What a user likes and dislikes"""

    username: str
    liked: tuple[str, ...]
    hated: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PeerAddress:
    """Where the server says a user can be reached"""

    host: str
    port: int
    obfuscated_port: int | None
