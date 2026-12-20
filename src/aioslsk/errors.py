"""Public re-exports for ``aioslsk.errors``"""

from ._model.errors import (
    AioSlskError,
    AuthenticationError,
    ClientStoppedError,
    DataDirLockedError,
    ListenError,
    PeerError,
    RequestTimeoutError,
    StoreError,
    StoreVersionError,
    InvalidTransferOperation,
    SubscriptionOverflowError,
    TransferError,
    TransferFailedError,
    TransferRemovedError,
    UnsafeDownloadPathError,
)

__all__ = [
    'AioSlskError',
    'AuthenticationError',
    'ClientStoppedError',
    'DataDirLockedError',
    'InvalidTransferOperation',
    'ListenError',
    'PeerError',
    'RequestTimeoutError',
    'StoreError',
    'StoreVersionError',
    'SubscriptionOverflowError',
    'TransferError',
    'TransferFailedError',
    'TransferRemovedError',
    'UnsafeDownloadPathError',
]
