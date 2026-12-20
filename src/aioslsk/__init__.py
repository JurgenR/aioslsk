"""aioslsk: an asyncio Soulseek client library

The public names are re-exported here and listed in ``__all__``. Everything
in a module or package whose name starts with an underscore is private, as is
anything that is not listed. ``aioslsk.protocol`` is public and provisional
"""

from ._api.handles import Transfer
from ._api.transfers import Transfers
from ._model.config import Config, Credentials
from ._model.enums import (
    AttemptStep,
    ClientState,
    QueueLocation,
    QueueWait,
    StateReason,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from ._model.paths import StrPath
from ._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot
from ._model.types import TransferId
from .client import Client

__all__ = [
    'AttemptStep',
    'Client',
    'ClientState',
    'Config',
    'Credentials',
    'FailureInfo',
    'QueueInfo',
    'QueueLocation',
    'QueueWait',
    'RetryInfo',
    'StateReason',
    'StrPath',
    'Transfer',
    'TransferDirection',
    'TransferFailure',
    'TransferId',
    'TransferSnapshot',
    'TransferState',
    'Transfers',
    'UserStatus',
]
