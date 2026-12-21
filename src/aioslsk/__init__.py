"""aioslsk: an asyncio Soulseek client library

The public names are re-exported here and listed in ``__all__``. Everything
in a module or package whose name starts with an underscore is private, as is
anything that is not listed. ``aioslsk.protocol`` is public and provisional
"""

from ._api.chat import Chat
from ._api.handles import Transfer
from ._api.interests import Interests
from ._api.rooms import Rooms
from ._api.transfers import Transfers
from ._api.users import Users
from ._api.watch import Watch
from ._model.config import Config, Credentials
from ._model.enums import (
    AttemptStep,
    BlockFlag,
    ClientState,
    QueueLocation,
    QueueWait,
    RoomLeftReason,
    RoomRole,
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
from ._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot
from ._model.types import TransferId
from ._model.users import PeerAddress, UserInfo, UserInterests, UserSnapshot, UserStats, UserStatusInfo
from .client import Client

__all__ = [
    'AttemptStep',
    'BlockFlag',
    'Chat',
    'Client',
    'ClientState',
    'Config',
    'Credentials',
    'FailureInfo',
    'Interests',
    'PeerAddress',
    'QueueInfo',
    'QueueLocation',
    'QueueWait',
    'Recommendation',
    'Recommendations',
    'RetryInfo',
    'RoomLeftReason',
    'RoomList',
    'RoomMember',
    'RoomRole',
    'RoomSnapshot',
    'Rooms',
    'SimilarUser',
    'StateReason',
    'StrPath',
    'Transfer',
    'TransferDirection',
    'TransferFailure',
    'TransferId',
    'TransferSnapshot',
    'TransferState',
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
]
