"""What is known about rooms"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .enums import RoomRole

__all__ = [
    'RoomList',
    'RoomMember',
    'RoomSnapshot',
]


def _frozen(mapping: Mapping[str, int]) -> Mapping[str, int]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True, slots=True)
class RoomMember:
    """What a room knows of a member, the rest is on the user"""

    country: str
    slots_free: int


@dataclass(frozen=True, slots=True)
class RoomSnapshot:
    """A room as it is now"""

    name: str
    private: bool
    joined: bool
    user_count: int
    """From the room list, or the number of members while joined"""
    members: Mapping[str, RoomMember]
    """Only while joined. The status and stats of a member are those of the
    user, see :meth:`.Users.get`
    """
    tickers: Mapping[str, str]
    """The ticker that each user has set"""
    owner: str | None
    operators: frozenset[str]
    private_members: frozenset[str]
    role: RoomRole
    """What we are in the room"""
    auto_join: bool
    """The room is in ``Config.rooms.auto_join``"""


@dataclass(frozen=True, slots=True)
class RoomList:
    """The rooms the server told about, with their number of users"""

    public: Mapping[str, int] = field(default_factory=dict)
    private_owned: Mapping[str, int] = field(default_factory=dict)
    """Private rooms that we own"""
    private: Mapping[str, int] = field(default_factory=dict)
    """Private rooms that we are a member of"""
    private_operated: Mapping[str, int] = field(default_factory=dict)
    """Private rooms that we are an operator of"""

    def __post_init__(self) -> None:
        for name in ('public', 'private_owned', 'private', 'private_operated'):
            object.__setattr__(self, name, _frozen(getattr(self, name)))
