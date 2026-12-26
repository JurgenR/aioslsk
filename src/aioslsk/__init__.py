"""aioslsk: an asyncio Soulseek client library

The public names are re-exported here and listed in ``__all__``. Everything
in a module or package whose name starts with an underscore is private, as is
anything that is not listed. ``aioslsk.protocol`` is public and provisional
"""

from ._api.chat import Chat
from ._api.handles import Transfer
from ._api.interests import Interests
from ._api.raw import Raw, RawMessage, RawStream
from ._api.readers import DownloadReader
from ._api.remote_shares import RemoteShares
from ._api.rooms import Rooms
from ._api.search import Search, Searches, Wishlist
from ._api.session import Session
from ._api.shares import Shares
from ._api.transfers import Transfers
from ._api.users import Users
from ._api.watch import Watch
from ._model.config import Config, Credentials
from ._model.distributed import DistributedSnapshot
from ._model.enums import (
    AttemptStep,
    BlockFlag,
    ClientState,
    QueueLocation,
    QueueWait,
    RemoteSharesStatus,
    RoomLeftReason,
    RoomRole,
    SearchFinishReason,
    SearchKind,
    ShareAccess,
    ShareStatus,
    StateReason,
    TransferDirection,
    TransferFailure,
    TransferState,
    UploadPermission,
    UserStatus,
)
from ._model.interests import Recommendation, Recommendations, SimilarUser
from ._model.paths import StrPath
from ._model.rooms import RoomList, RoomMember, RoomSnapshot
from ._model.search import SearchResult, SearchSnapshot
from ._model.shares import (
    AudioAttributes,
    DirectoryListing,
    RemoteDirectory,
    RemoteFile,
    ScanIssue,
    ScanResult,
    SearchMatches,
    SharedDirectorySnapshot,
    SharedFile,
    ShareScanResult,
    SharesListing,
    ShareStats,
)
from ._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot, TransferStats
from ._model.types import ListingId, SearchId, ShareId, TransferId
from ._model.users import PeerAddress, UserInfo, UserInterests, UserSnapshot, UserStats, UserStatusInfo
from .client import Client

__all__ = [
    'AttemptStep',
    'AudioAttributes',
    'BlockFlag',
    'Chat',
    'Client',
    'ClientState',
    'Config',
    'Credentials',
    'DirectoryListing',
    'DistributedSnapshot',
    'DownloadReader',
    'FailureInfo',
    'Interests',
    'ListingId',
    'PeerAddress',
    'QueueInfo',
    'QueueLocation',
    'QueueWait',
    'Raw',
    'RawMessage',
    'RawStream',
    'Recommendation',
    'Recommendations',
    'RemoteDirectory',
    'RemoteFile',
    'RemoteShares',
    'RemoteSharesStatus',
    'RetryInfo',
    'RoomLeftReason',
    'RoomList',
    'RoomMember',
    'RoomRole',
    'RoomSnapshot',
    'Rooms',
    'ScanIssue',
    'ScanResult',
    'Search',
    'SearchFinishReason',
    'SearchId',
    'SearchKind',
    'SearchMatches',
    'SearchResult',
    'SearchSnapshot',
    'Searches',
    'Session',
    'ShareAccess',
    'ShareId',
    'ShareScanResult',
    'ShareStats',
    'ShareStatus',
    'SharedDirectorySnapshot',
    'SharedFile',
    'Shares',
    'SharesListing',
    'SimilarUser',
    'StateReason',
    'StrPath',
    'Transfer',
    'TransferDirection',
    'TransferFailure',
    'TransferId',
    'TransferSnapshot',
    'TransferState',
    'TransferStats',
    'Transfers',
    'UploadPermission',
    'UserInfo',
    'UserInterests',
    'UserSnapshot',
    'UserStats',
    'UserStatus',
    'UserStatusInfo',
    'Users',
    'Watch',
    'Wishlist',
]
