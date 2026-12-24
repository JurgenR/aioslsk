"""The events of the public event bus

Every event is a frozen value that describes a change after it happened. A
subscription to a class receives its subclasses too, so ``ClientEvent`` is
every event about the client itself
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import Config
from .enums import (
    ClientState,
    RemoteSharesStatus,
    RoomLeftReason,
    SearchFinishReason,
    ShareStatus,
    StateReason,
    TransferState,
    UserStatus,
)
from .interests import Recommendations, SimilarUser
from .rooms import RoomList
from .search import SearchResult, SearchSnapshot
from .shares import ScanResult, SharedDirectorySnapshot
from .transfers import TransferSnapshot
from .types import ListingId, SearchId, ShareId, TransferId
from .users import UserInfo, UserInterests

__all__ = [
    'AdminMessageReceived',
    'ChatEvent',
    'ClientEvent',
    'ClientStateChanged',
    'ConfigChanged',
    'Event',
    'FriendAdded',
    'FriendRemoved',
    'InterestEvent',
    'Kicked',
    'PrivateMessageReceived',
    'PrivilegeEvent',
    'PrivilegesChanged',
    'PublicChatMessageReceived',
    'RecommendationsReceived',
    'RemoteSharesChanged',
    'RoomEvent',
    'RoomJoined',
    'RoomLeft',
    'RoomListUpdated',
    'RoomMembershipChanged',
    'RoomMessageReceived',
    'RoomOperatorChanged',
    'RoomTickerChanged',
    'RoomUserJoined',
    'RoomUserLeft',
    'ScanFinished',
    'ScanProgressed',
    'ScanStarted',
    'SearchEvent',
    'SearchFinished',
    'SearchRequestReceived',
    'SearchResultReceived',
    'SearchStarted',
    'ShareEvent',
    'SharedDirectoryAdded',
    'SharedDirectoryRemoved',
    'SharedDirectoryStatusChanged',
    'SharedDirectoryUpdated',
    'SimilarUsersReceived',
    'TransferAdded',
    'TransferEvent',
    'TransferRemoved',
    'TransferStateChanged',
    'TransfersProgressed',
    'UserBlocked',
    'UserEvent',
    'UserInfoReceived',
    'UserInterestsReceived',
    'UserStatsUpdated',
    'UserStatusChanged',
    'UserUnblocked',
    'UserUnwatched',
    'UserWatched',
]


@dataclass(frozen=True, slots=True)
class Event:
    """Base class of all events"""


@dataclass(frozen=True, slots=True)
class ClientEvent(Event):
    """Events about the client itself"""


@dataclass(frozen=True, slots=True)
class ClientStateChanged(ClientEvent):
    """The client went from one state to another"""

    previous: ClientState
    current: ClientState
    reason: StateReason | None = None
    """Why, where the change needs an explanation. ``None`` for the ordinary
    progress of connecting
    """


@dataclass(frozen=True, slots=True)
class ConfigChanged(ClientEvent):
    """The configuration was replaced"""

    config: Config
    previous: Config
    restart_required: bool = False
    """Part of the change only takes effect when the client starts again,
    until then the values it started with stay in use
    """


@dataclass(frozen=True, slots=True)
class AdminMessageReceived(ClientEvent):
    """The server sent a message to everyone, for example before it goes down"""

    message: str


@dataclass(frozen=True, slots=True)
class Kicked(ClientEvent):
    """The same account logged in elsewhere and the server ended this session"""


@dataclass(frozen=True, slots=True)
class PrivilegeEvent(Event):
    """Events about privileges"""


@dataclass(frozen=True, slots=True)
class PrivilegesChanged(PrivilegeEvent):
    """We got, lost or extended our privileges, or gave a part of them away

    It is not published because time passed. The first answer of the server
    after a login is always published

    :param time_left: zero without privileges
    :param previous: what was left of them just before, ``None`` for the first
        answer after a login
    """

    time_left: timedelta
    previous: timedelta | None


@dataclass(frozen=True, slots=True)
class TransferEvent(Event):
    """Events about transfers"""


@dataclass(frozen=True, slots=True)
class TransferAdded(TransferEvent):
    """A transfer was created"""

    snapshot: TransferSnapshot


@dataclass(frozen=True, slots=True)
class TransferStateChanged(TransferEvent):
    """A transfer went from one state to another"""

    snapshot: TransferSnapshot
    """The transfer in its new state"""
    previous: TransferState


@dataclass(frozen=True, slots=True)
class TransfersProgressed(TransferEvent):
    """The transfers that moved bytes since the last event, in the order that
    they were created
    """

    updates: tuple[TransferSnapshot, ...]


@dataclass(frozen=True, slots=True)
class TransferRemoved(TransferEvent):
    """A transfer was forgotten"""

    transfer_id: TransferId
    snapshot: TransferSnapshot
    """The transfer as it was when it was removed"""


@dataclass(frozen=True, slots=True)
class UserEvent(Event):
    """Events about users"""


@dataclass(frozen=True, slots=True)
class UserStatusChanged(UserEvent):
    """The status of a followed user is now another one

    It does not come for the reset that follows a lost connection. The first
    status after a reconnect has ``previous=None``
    """

    user: str
    previous: UserStatus | None


@dataclass(frozen=True, slots=True)
class UserStatsUpdated(UserEvent):
    """The stats of a followed user were replaced"""

    user: str


@dataclass(frozen=True, slots=True)
class UserInfoReceived(UserEvent):
    """A user answered a request for its information"""

    username: str
    info: UserInfo


@dataclass(frozen=True, slots=True)
class RemoteSharesChanged(UserEvent):
    """A list of shares that was opened has another status, or more of it came
    in. The latter is told at most once a second

    :param progress: from 0 to 1, ``None`` before the first data
    """

    listing_id: ListingId
    username: str
    status: RemoteSharesStatus
    progress: float | None
    directory_count: int
    file_count: int


@dataclass(frozen=True, slots=True)
class UserInterestsReceived(UserEvent):
    """The server answered a request for the interests of a user"""

    username: str
    interests: UserInterests


@dataclass(frozen=True, slots=True)
class UserWatched(UserEvent):
    """The first watch of a user was opened"""

    user: str


@dataclass(frozen=True, slots=True)
class UserUnwatched(UserEvent):
    """The last watch of a user was closed"""

    user: str


@dataclass(frozen=True, slots=True)
class FriendAdded(UserEvent):
    """A user was added to the friends of the configuration"""

    user: str


@dataclass(frozen=True, slots=True)
class FriendRemoved(UserEvent):
    """A user was removed from the friends of the configuration"""

    user: str


@dataclass(frozen=True, slots=True)
class UserBlocked(UserEvent):
    """A user was added to the blocked users of the configuration"""

    user: str


@dataclass(frozen=True, slots=True)
class UserUnblocked(UserEvent):
    """A user was removed from the blocked users of the configuration"""

    user: str


@dataclass(frozen=True, slots=True)
class ChatEvent(Event):
    """Events about private chat"""


@dataclass(frozen=True, slots=True)
class PrivateMessageReceived(ChatEvent):
    """A user, or the server, sent us a private message"""

    username: str
    text: str
    timestamp: datetime
    from_server: bool
    """The message came from the server itself and not from a user"""


@dataclass(frozen=True, slots=True)
class RoomEvent(Event):
    """Events about rooms"""


@dataclass(frozen=True, slots=True)
class RoomJoined(RoomEvent):
    """We are in the room, the snapshot of the room has its members"""

    room: str


@dataclass(frozen=True, slots=True)
class RoomLeft(RoomEvent):
    """We are no longer in the room"""

    room: str
    reason: RoomLeftReason


@dataclass(frozen=True, slots=True)
class RoomUserJoined(RoomEvent):
    """A user entered a room that we are in"""

    room: str
    user: str


@dataclass(frozen=True, slots=True)
class RoomUserLeft(RoomEvent):
    """A user left a room that we are in"""

    room: str
    user: str


@dataclass(frozen=True, slots=True)
class RoomMessageReceived(RoomEvent):
    """A message in a room that we are in"""

    room: str
    user: str
    text: str
    timestamp: datetime


@dataclass(frozen=True, slots=True)
class PublicChatMessageReceived(RoomEvent):
    """A message of the public chat, which carries what is said in every
    public room
    """

    room_name: str
    user: str
    text: str


@dataclass(frozen=True, slots=True)
class RoomTickerChanged(RoomEvent):
    """The ticker of a user in a room that we are in was set or removed"""

    room: str
    username: str
    ticker: str | None
    """``None`` when it was removed"""


@dataclass(frozen=True, slots=True)
class RoomMembershipChanged(RoomEvent):
    """A user became a member of a private room, or stopped being one. The
    user can be ourselves
    """

    room: str
    username: str
    granted: bool


@dataclass(frozen=True, slots=True)
class RoomOperatorChanged(RoomEvent):
    """A user became an operator of a private room, or stopped being one. The
    user can be ourselves
    """

    room: str
    username: str
    granted: bool


@dataclass(frozen=True, slots=True)
class RoomListUpdated(RoomEvent):
    """The server sent the list of rooms"""

    rooms: RoomList


@dataclass(frozen=True, slots=True)
class InterestEvent(Event):
    """Events about interests and recommendations"""


@dataclass(frozen=True, slots=True)
class RecommendationsReceived(InterestEvent):
    """The server answered a request for recommendations"""

    recommendations: Recommendations
    item: str | None = None
    """The item that was asked about, when it was a request for an item"""
    is_global: bool = False
    """The recommendations are those of all users"""


@dataclass(frozen=True, slots=True)
class SimilarUsersReceived(InterestEvent):
    """The server answered a request for similar users"""

    users: tuple[SimilarUser, ...]
    item: str | None = None
    """The item that was asked about, when it was a request for an item"""


@dataclass(frozen=True, slots=True)
class ShareEvent(Event):
    """Events about the shared directories"""


@dataclass(frozen=True, slots=True)
class ScanStarted(ShareEvent):
    """The shared directories are being read"""

    share_ids: tuple[ShareId, ...]


@dataclass(frozen=True, slots=True)
class ScanProgressed(ShareEvent):
    """How far the scan is in a shared directory, published now and then"""

    share_id: ShareId
    folders_seen: int
    files_seen: int
    metadata_pending: int
    """Files found by this scan whose attributes are still to be read"""


@dataclass(frozen=True, slots=True)
class ScanFinished(ShareEvent):
    """A scan ended, also when it was cancelled"""

    result: ScanResult


@dataclass(frozen=True, slots=True)
class SharedDirectoryAdded(ShareEvent):
    """A directory is shared from now on, its files are found by a scan"""

    snapshot: SharedDirectorySnapshot


@dataclass(frozen=True, slots=True)
class SharedDirectoryUpdated(ShareEvent):
    """The settings of a shared directory changed, or the name that others see
    for it. This does not tell that other files were found
    """

    snapshot: SharedDirectorySnapshot


@dataclass(frozen=True, slots=True)
class SharedDirectoryRemoved(ShareEvent):
    """A directory is not shared any more

    :param snapshot: how it was before
    """

    snapshot: SharedDirectorySnapshot


@dataclass(frozen=True, slots=True)
class SharedDirectoryStatusChanged(ShareEvent):
    snapshot: SharedDirectorySnapshot
    previous: ShareStatus


@dataclass(frozen=True, slots=True)
class SearchEvent(Event):
    """Events about searches"""


@dataclass(frozen=True, slots=True)
class SearchRequestReceived(SearchEvent):
    """Another user searched, and we looked in our shares for it

    :param result_count: the files that were found, with the ones that the user
        only sees as locked
    """

    username: str
    query: str
    result_count: int


@dataclass(frozen=True, slots=True)
class SearchStarted(SearchEvent):
    """A search of ours was sent, one of the wishlist too"""

    search: SearchSnapshot


@dataclass(frozen=True, slots=True)
class SearchResultReceived(SearchEvent):
    """A user has something for a search of ours"""

    search_id: SearchId
    result: SearchResult


@dataclass(frozen=True, slots=True)
class SearchFinished(SearchEvent):
    """A search of ours is over, no results come in any more"""

    search: SearchSnapshot
    reason: SearchFinishReason
