"""Values about our own searches"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .enums import SearchKind
from .shares import RemoteFile
from .types import SearchId

__all__ = ['SearchResult', 'SearchSnapshot']


@dataclass(frozen=True, slots=True)
class SearchResult:
    """What one user has for a search

    :param locked: files that the user tells about, but gives no access to
    :param average_speed: of the uploads of the user, in bytes per second
    :param queue_size: files that wait at the user to be uploaded
    """

    username: str
    files: tuple[RemoteFile, ...]
    locked: tuple[RemoteFile, ...]
    has_free_slots: bool
    average_speed: int
    queue_size: int


@dataclass(frozen=True, slots=True)
class SearchSnapshot:
    """A search as it was at one moment

    :param room: the room that is searched, for ``SearchKind.ROOM``
    :param username: the user that is searched, for ``SearchKind.USER``
    :param result_count: the results that are kept
    :param dropped: the results that came after the search had as many as it
        keeps
    """

    id: SearchId
    query: str
    kind: SearchKind
    room: str | None
    username: str | None
    started_at: datetime
    result_count: int
    dropped: int
